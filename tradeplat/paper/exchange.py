"""In-memory paper exchange (M5): orders, fills, positions, ledger. Spot, long-only, no network, no real money.

Entries can only be created through `submit_entry`, which runs the risk engine first (never bypassable). Persistence
and the HTTP API are a later slice. Documented limits: OHLCV fill model (see fills.py); every fill pays the taker fee
(conservative: the config has no maker rate); partial fills are capped by `participation` x bar volume; minimum
notional is checked on the order, not on each partial fill.
"""
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from enum import StrEnum
from fractions import Fraction
from typing import Any

from tradeplat.core.config import RiskConfig, TradingMode
from tradeplat.core.decimals import canonical_text, ensure_expandable
from tradeplat.core.schemas import MarketSnapshot, PortfolioSnapshot, Position, RiskDecision, TradeProposal
from tradeplat.core.timeframes import Timeframe
from tradeplat.paper import journal_records as jr
from tradeplat.paper.bars import BarConflictError, BarError, BarOrderError, identify
from tradeplat.paper.events import (
    ContractError,
    EventType,
    RiskEvent,
    forget_after,
    proposal_fingerprint,
    record,
)
from tradeplat.paper.exact_units import ExactArithmeticError, add, sub, total
from tradeplat.paper.fills import Bar, OrderType, Side, fill_price, floor_to_step
from tradeplat.paper.gaps import BarGap, detect_gap
from tradeplat.paper.journal import AckLost, GenesisIdentity, InMemoryJournal, JournalUnit
from tradeplat.paper.journal_meta import deposit_meta, fill_meta
from tradeplat.paper.journal_replay import replay_journal
from tradeplat.paper.ledger import CAPITAL, CASH, FEES, REALIZED, Entry, Ledger, LedgerError, Line, asset
from tradeplat.paper.numeric import RULES, NumericError, NumericPolicy, exact, to_decimal
from tradeplat.paper.order_events import NULL, OrderEvent, OrderEventLog, OrderEventType
from tradeplat.paper.recovery import head_fingerprint, load_eligible, reconstruct, state_verified
from tradeplat.trading.risk import evaluate
from tradeplat.trading.rules import (
    cash_violations,
    exposure_violations,
    loss_limit_violations,
    risk_budget,
    stop_risk_violations,
)

ZERO = Decimal(0)


class Status(StrEnum):
    OPEN = "OPEN"
    PARTIALLY_FILLED = "PARTIALLY_FILLED"
    FILLED = "FILLED"
    CANCELED = "CANCELED"
    EXPIRED = "EXPIRED"


LIVE = (Status.OPEN, Status.PARTIALLY_FILLED)
MAX_VALUE_DIGITS = 40  # the same finite-form limit as numeric.to_decimal


def _fr(x: Decimal) -> Fraction:
    """A stored Decimal as an exact Fraction; anything but a finite Decimal is refused with fixed text."""
    try:
        return Fraction(ensure_expandable(x))  # the guard runs before any expansion
    except ValueError:
        raise ExactArithmeticError("invalid amount") from None


def _expandable(x: object) -> bool:
    try:
        ensure_expandable(x)
    except ValueError:
        return False
    return True


def _dec(f: Fraction) -> Decimal:
    """The exact Decimal of a Fraction (a transient valuation, not a posting): never rounded, refused if it has no
    finite form within the digit limit. Built from the digit tuple, so the ambient context cannot touch it."""
    k = 0
    while (10**k) % f.denominator:
        k += 1
        if k > MAX_VALUE_DIGITS:
            raise NumericError("value has no finite decimal form")
    n = f.numerator * (10**k // f.denominator)
    return Decimal((int(n < 0), tuple(int(c) for c in str(abs(n))), -k))


def _free_cash(cash: Fraction, held: Fraction, quantum: Decimal) -> Decimal:
    """What may still be spent: max(cash - held, 0) rounded DOWN to the quote quantum, so it is never overstated. A
    cash requirement that is a multiple of the quantum is refused by `required > free` exactly when it is refused by the
    exact comparison, so at fill time this loses nothing."""
    q = _fr(quantum)
    return _dec(max(cash - held, Fraction(0)) // q * q)
# the risk-event reason text of a bar-time cancellation -> its closed OrderEvent cancel reason
_CANCEL_REASON = {"entries_blocked_at_bar_start": "entries_blocked"}
# Within one bar the intra-bar order is unknown: stops are served first, so SL beats TP when both are hit.
PRIORITY = {OrderType.STOP_LOSS: 0, OrderType.MARKET: 1, OrderType.TAKE_PROFIT: 2, OrderType.LIMIT: 3}


@dataclass
class Order:
    order_id: str
    symbol: str
    side: Side
    kind: OrderType
    qty: Decimal
    price: Decimal | None
    step_size: Decimal
    tick_size: Decimal
    created_at: datetime
    active_from: datetime | None  # None = not yet armed (protective order whose entry has not filled)
    expires_at: datetime | None = None
    parent_id: str | None = None
    reserved_cash: Decimal = ZERO
    filled_qty: Decimal = ZERO
    status: Status = Status.OPEN
    original_qty: Decimal = ZERO  # the definition at creation, never changed (qty is the effective quantity)
    terminal_reason: str | None = None  # "COMPLETE" or "DUST" once FILLED (order-status-v1)
    residual_qty: Decimal = ZERO  # what a DUST order left unfilled: below one step, terminal

    def __post_init__(self) -> None:
        if self.original_qty == 0:
            self.original_qty = self.qty

    def __setattr__(self, name: str, value: object) -> None:
        if name == "original_qty" and self.__dict__.get(name, ZERO) != 0 and value != self.__dict__[name]:
            raise AttributeError("original_qty is immutable")
        object.__setattr__(self, name, value)

    @property
    def effective_qty(self) -> Decimal:
        return self.qty

    @property
    def remaining(self) -> Decimal:
        return sub(self.qty, self.filled_qty)


@dataclass(frozen=True)
class Fill:
    fill_id: str
    order_id: str
    symbol: str
    side: Side
    qty: Decimal
    price: Decimal
    fee: Decimal
    at: datetime


@dataclass(frozen=True)
class Submission:
    """The first and only outcome of a trade id; a retry returns it instead of deciding again."""
    fingerprint: str
    decision: RiskDecision
    order_id: str | None  # the entry order, or None when it was rejected
    event_id: str | None  # the rejection event, or None when it was accepted
    at: datetime
    # The high-water-mark transition this submission committed (also for a rejection) and what it was computed from.
    # The marks are CALLER-SUPPLIED: they record what informed the decision, not that the prices were authentic.
    peak_before: Decimal | None = None
    peak_after: Decimal | None = None
    equity_used: Decimal | None = None
    marks_used: tuple[tuple[str, Decimal], ...] = ()
    risk_config_sha256: str = ""  # the exchange-level risk configuration this outcome was decided under


class LifecycleError(ValueError):
    """A fill does not belong to the lifecycle the position holds. Fixed text; the whole bar is rolled back."""


class OperatorError(ValueError):
    """An operator action was refused; `args[0]` is a fixed code (unauthorized, stale_authorization, ...)."""


class AccountingIntegrityError(ValueError):
    """The ledger and the fills disagree, or an exit cannot be tied to its entry: no accounting claim is made.
    `code` is a fixed identifier (never free text), the only thing a ReportingFailure keeps about it."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class ReportingFailure:
    """A report that could not be produced. The trading outcome it was about stands; this record is how the
    failure stays visible (never swallowed). kind: "diagnostic" (the report itself) or "accounting_integrity".
    `message` is a fixed code or an exception class name, never raw exception text."""
    kind: str
    subject_id: str
    bar_key: str
    message: str


@dataclass(frozen=True)
class Lifecycle:
    """Approval evidence for one position, fixed at submission and never changed by fills, cancels or exits."""
    entry_order_id: str  # one lifecycle per symbol at a time (M4 symbol_already_held), so the entry order identifies it
    symbol: str
    submission_equity: Decimal  # equity of the very snapshot M4 judged the proposal against
    submission_budget: Decimal  # risk_budget(submission_equity): what this trade was approved to lose
    risk_config_sha256: str
    submitted_at: datetime


@dataclass(frozen=True)
class _LedgerView:
    """Exact balances of every stored account (a sorted tuple, so it cannot change after it was checked)."""
    balanced: bool
    accounts: tuple[tuple[str, Decimal], ...]

    def balance(self, account: str) -> Decimal:
        return next((b for a, b in self.accounts if a == account), ZERO)  # an account with no lines has balance 0


@dataclass
class Pos:
    qty: Decimal = ZERO
    cost: Decimal = ZERO  # gross cost of what is held (fees are separate ledger lines)
    entry_fees: Decimal = ZERO  # entry fees posted for what is still held: an attribution, never a second posting
    lifecycle_id: str = ""  # held lifecycle (entry order id); empty when flat; a projection


@dataclass
class PaperExchange:
    cfg: RiskConfig
    initial_cash: Decimal
    now: datetime
    policy: NumericPolicy
    participation: Decimal = Decimal("0.1")  # max share of a bar's volume the simulated account can take
    mode: TradingMode = TradingMode.PAPER
    ledger: Ledger = field(default_factory=Ledger)
    orders: dict[str, Order] = field(default_factory=dict)
    fills: list[Fill] = field(default_factory=list)
    positions: dict[str, Pos] = field(default_factory=dict)
    risk_events: list[RiskEvent] = field(default_factory=list)
    order_events: OrderEventLog = field(default_factory=OrderEventLog)  # append-only order definitions and endings
    reporting_failures: list[ReportingFailure] = field(default_factory=list)
    _event_ids: dict[str, str] = field(default_factory=dict)  # event_id -> content fingerprint
    _submissions: dict[str, Submission] = field(default_factory=dict)  # trade_id -> its one outcome
    _lifecycles: dict[str, Lifecycle] = field(default_factory=dict)  # entry order id -> approval evidence
    _fill_budgets: dict[str, Decimal] = field(default_factory=dict)  # BUY fill id -> budget that authorized it
    halted: bool = False
    _seen_trades: set[str] = field(default_factory=set)
    _bars: dict[str, str] = field(default_factory=dict)  # committed bar key -> content fingerprint
    _checkpoint: dict[tuple[str, str], datetime] = field(default_factory=dict)  # (symbol, timeframe) -> last open (UTC)
    _bound_timeframe: dict[str, str] = field(default_factory=dict)  # symbol -> the one timeframe it has been fed
    _bar_gaps: list[BarGap] = field(default_factory=list)  # missing-bar observations, committed with their bar
    _gap_ids: dict[str, str] = field(default_factory=dict)  # gap_id -> content fingerprint
    _peak: Decimal = ZERO
    _marks: dict[str, Decimal] = field(default_factory=dict)  # last closed-bar price per symbol
    _policy_fp: str = ""  # policy identity at creation; reconcile refuses a different one
    _risk_config_sha256: str = ""  # risk configuration identity at creation; a submission refuses a different one
    _rules: dict[str, tuple[Decimal, Decimal]] = field(default_factory=dict)  # symbol -> (tick, step)
    journal: InMemoryJournal | None = None  # when set, every committed operation is also one journal unit
    _epoch: int = 0  # the writer epoch this exchange holds on the journal
    _unit_depth: int = 0
    _cleared: set[str] = field(default_factory=set)  # integrity failures an operator examined and cleared

    def __post_init__(self) -> None:
        self.policy.check_initial_cash(self.initial_cash)
        self.ledger.post(Entry("deposit:initial", self.now, "initial balance",
                               (Line(CASH, debit=self.initial_cash), Line(CAPITAL, credit=self.initial_cash)),
                               deposit_meta(amount=self.initial_cash, policy_fingerprint=self.policy.fingerprint)))
        self._peak = self.initial_cash
        self._policy_fp = self.policy.fingerprint
        self._risk_config_sha256 = self.cfg.sha256
        if self.journal is not None:
            if self.journal.genesis != self.genesis_identity().hash or self.journal.entries:
                raise ValueError("a new exchange needs an empty journal created for its own genesis identity")
            self._epoch = self.journal.take_over(self.journal.epoch)
            self._commit_unit(JournalUnit("operator", "genesis", (jr.ledger_entry(self.ledger.entries[0]),)))

    # ---- journal ---------------------------------------------------------------------------------------------
    def genesis_identity(self) -> GenesisIdentity:
        return GenesisIdentity(self.cfg.sha256, self.policy.fingerprint, self.initial_cash, str(self.mode),
                               self.participation)

    def _commit_unit(self, unit: JournalUnit) -> None:
        journal = self.journal
        if journal is None:
            raise ValueError("no journal")
        try:
            journal.commit(unit, self._epoch)
        except AckLost:  # committed, acknowledgement lost: the identical retry returns the stored unit
            journal.commit(unit, self._epoch)

    def _mark(self) -> tuple[int, int, int, int, set[str], int, int]:
        return (len(self.order_events.events), len(self.risk_events), len(self.ledger.entries), len(self.fills),
                set(self._fill_budgets), len(self._bar_gaps), len(self.reporting_failures))

    def _evidence_since(self, m: tuple[int, int, int, int, set[str], int, int]) -> tuple[jr.Evidence, ...]:
        """New evidence in one fixed order: risk events, order events, then per fill the fill, its ledger entry and the
        budget that authorized it, then gaps and reporting failures. Within each stream the list order is kept."""
        n_oe, n_risk, n_led, n_fills, budgets, n_gaps, n_fail = m
        out = [jr.risk_event(e) for e in self.risk_events[n_risk:]]
        out += [jr.order_event(e) for e in self.order_events.events[n_oe:]]
        seen = set()
        for f in self.fills[n_fills:]:
            out += [jr.fill(f), jr.ledger_entry(self.ledger._by_id[f.fill_id])]
            seen.add(f.fill_id)
            if f.fill_id in self._fill_budgets and f.fill_id not in budgets:
                out.append(jr.fill_budget(f.fill_id, self._fill_budgets[f.fill_id]))
        out += [jr.ledger_entry(e) for e in self.ledger.entries[n_led:] if e.entry_id not in seen]
        out += [jr.bar_gap(g) for g in self._bar_gaps[n_gaps:]]
        out += [jr.reporting_failure(f.kind, f.subject_id, f.bar_key, f.message)
                for f in self.reporting_failures[n_fail:]]
        return tuple(out)

    @contextmanager
    def _unit(self, unit_type: str, key: str) -> Iterator[list[jr.Evidence]]:
        """One operation = one journal unit. Nested operations (a halt that cancels) add to the outer unit. The commit
        is the LAST step of the body, so a refusal reaches the caller's own rollback; extra evidence (records the
        operation itself builds) is appended to the yielded list."""
        start = self._mark()
        extra: list[jr.Evidence] = []
        self._unit_depth += 1
        try:
            yield extra
        finally:
            self._unit_depth -= 1
        if self._unit_depth == 0 and self.journal is not None:
            evidence = self._evidence_since(start) + tuple(extra)
            if evidence:
                self._commit_unit(JournalUnit(unit_type, key, evidence))

    # ---- state -----------------------------------------------------------------------------------------------
    @property
    def cash(self) -> Decimal:
        return self.ledger.balance(CASH)

    def halt(self, *, now: datetime, action_id: str | None = None) -> None:
        """Stop new exposure: pending entries are cancelled (a partly filled entry keeps its protective exits) and one
        HALT_ENTRY_CANCELLED event is recorded per entry that really was cancelled. All or nothing: if anything fails
        the exchange is exactly as it was and the error propagates. Single writer: not safe against concurrent calls."""
        if now.utcoffset() is None:
            raise ValueError("halt needs a timezone-aware time")
        was_halted, restore = self.halted, self._snapshot()
        key = action_id or f"halt@{now.astimezone(UTC).isoformat()}"
        try:
            with self._unit("halt", key) as extra:
                self.halted = True
                done, failed = self._cancel_live_entries(now, "halt", key)
                if failed:
                    raise failed[0][1]
                for o in done:
                    record(self.risk_events, self._event_ids, self._halt_event(o, now, "halt", None, "direct_halt"))
                if not (was_halted and not done):  # a halt that changed nothing is not an event
                    extra.append(jr.action(key, "halt", "system", now, ""))
        except BaseException:
            restore()
            self.halted = was_halted
            raise

    def _cancel_live_entries(self, at: datetime, reason: str,
                             cause_ref: str) -> tuple[list[Order], list[tuple[Order, Exception]]]:
        """Cancel every live BUY on its own, so one failure does not stop the rest. Returns the orders that really
        moved to CANCELED and the ones whose cancellation raised."""
        done: list[Order] = []
        failed: list[tuple[Order, Exception]] = []
        for o in [x for x in self.orders.values() if x.side is Side.BUY and x.status in LIVE]:
            try:
                self.cancel(o.order_id, action_id=cause_ref, at=at, actor="system", reason=reason)
            except Exception as exc:  # noqa: BLE001 - reported by the caller; BaseException still propagates
                failed.append((o, exc))
                continue
            if o.status is Status.CANCELED:
                done.append(o)
        return done, failed

    @staticmethod
    def _halt_event(o: Order, at: datetime, stage: str, bar_key: str | None, reason: str) -> RiskEvent:
        evidence = {"filled_qty": canonical_text(o.filled_qty), "reason": reason, "symbol": o.symbol}
        return RiskEvent(o.order_id, at, ("halt_entry_cancelled",), stage, bar_key, EventType.HALT_ENTRY_CANCELLED,
                         tuple(sorted(evidence.items())))

    def _cancel_and_report(self, at: datetime, bar_key: str, reason: str) -> None:
        """Fail-closed cleanup inside or after a bar: it never raises an ordinary Exception, so it can neither reverse a
        valid protective exit nor replace the error being handled. A cancellation that raised is a diagnostic failure
        (the entry stays blocked by `entries_blocked`); an event is recorded only for a confirmed cancellation."""
        done, failed = self._cancel_live_entries(at, _CANCEL_REASON.get(reason, reason), bar_key)
        for o, exc in failed:
            self._note_diagnostic(o.order_id, bar_key, f"cancel_failed:{type(exc).__name__}")
        for o in done:
            try:
                record(self.risk_events, self._event_ids, self._halt_event(o, at, "execution", bar_key, reason))
            except Exception as exc:  # noqa: BLE001
                self._note_diagnostic(o.order_id, bar_key, f"event_failed:{type(exc).__name__}")

    def _note_diagnostic(self, subject_id: str, bar_key: str, message: str) -> None:
        """One diagnostic per logical problem: the same subject, operation and error class is noted once (the first bar
        stays on record), so an unresolved cancellation cannot grow the list on every later bar. A different order, a
        different operation or a different error class is a different problem and is kept."""
        if not any(f.kind == "diagnostic" and (f.subject_id, f.message) == (subject_id, message)
                   for f in self.reporting_failures):
            self.reporting_failures.append(ReportingFailure("diagnostic", subject_id, bar_key, message))

    def _record_numeric_halt(self, bar: Bar) -> None:
        try:
            record(self.risk_events, self._event_ids, RiskEvent(
                bar.key, bar.close_time, ("numeric_halt",), "execution", bar.key, EventType.NUMERIC_HALT,
                (("error", "NumericError"), ("symbol", bar.symbol))))  # no amounts, fill ids or message text
        except Exception as exc:  # noqa: BLE001 - must never replace the NumericError being handled
            self._note_diagnostic(bar.key, bar.key, f"event_failed:{type(exc).__name__}")

    @property
    def integrity_blocked(self) -> bool:
        """An accounting-integrity failure is on record. Derived from the record itself, so it can never outlive the
        failure it explains (a rolled-back bar takes both away). Nothing clears it automatically."""
        return any(rf.kind == "accounting_integrity" and self._failure_id(rf) not in self._cleared
                   for rf in self.reporting_failures)

    @staticmethod
    def _failure_id(rf: ReportingFailure) -> str:
        return jr.reporting_failure(rf.kind, rf.subject_id, rf.bar_key, rf.message).ident

    @property
    def entries_blocked(self) -> bool:
        return self.halted or self.integrity_blocked

    def resume(self) -> None:
        if self.journal is not None:  # with a journal, a resume is an audited operator act (resume_entries)
            raise ValueError("a journaled exchange resumes only through resume_entries")
        if self.integrity_blocked:  # an ordinary resume must not wave through a corrupted-accounting condition
            raise AccountingIntegrityError("integrity_block_unresolved")
        self.halted = False

    def _reserved(self) -> Fraction:
        """Cash held by live entry orders, exact (it repeats for thirds); each share is never rounded on its own."""
        return sum((_fr(o.reserved_cash) * _fr(o.remaining) / _fr(o.qty) for o in self.orders.values()
                    if o.side is Side.BUY and o.status in LIVE), Fraction(0))

    def portfolio_snapshot(self, marks: dict[str, Decimal], now: datetime) -> PortfolioSnapshot:
        """Read-only. The high-water mark moves only inside a committed submission or record_valuation()."""
        snap, _ = self._valued(marks, now)
        return snap

    def record_valuation(self, marks: dict[str, Decimal], now: datetime, *, action_id: str) -> PortfolioSnapshot:
        """Value the account and commit the new high-water mark as its own journal unit (key = action_id, so the same
        action never advances it twice). All or nothing: a failed build or commit leaves the peak where it was."""
        if not action_id or now.utcoffset() is None:
            raise ValueError("a valuation needs an action id and a timezone-aware time")
        snap, _ = self._valued(marks, now)
        old = self._peak
        if any(u.unit_type == "valuation" and u.unit_key == action_id for u in self._journal_units()):
            return snap  # the same action: its peak transition is already committed
        restore = self._snapshot()
        try:
            with self._unit("valuation", action_id) as extra:
                self._peak = snap.peak_equity
                extra.append(jr.valuation(action_id, now, old, snap.peak_equity, snap.equity,
                                          tuple(sorted(marks.items()))))
        except BaseException:
            restore()
            self._peak = old
            raise
        return snap

    def _journal_units(self) -> list[JournalUnit]:
        return [e.unit for e in self.journal.entries] if self.journal is not None else []

    def _valued(self, marks: dict[str, Decimal], now: datetime) -> tuple[PortfolioSnapshot, Decimal]:
        """The snapshot and the equity it was built from. Mutates nothing: the caller decides when the peak advances."""
        positions = []
        cash = _fr(self.cash)
        equity_f = cash
        for sym, p in self.positions.items():
            if p.qty > 0:
                if sym not in marks:
                    raise ValueError(f"no mark price for held symbol {sym}")
                value = _fr(p.qty) * _fr(marks[sym])
                equity_f += value
                positions.append(Position(symbol=sym, notional=_dec(value), unrealized_pnl=_dec(value - _fr(p.cost))))
        equity = _dec(equity_f)
        peak = max(self._peak, equity)
        day = now.astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
        week = day - timedelta(days=day.weekday())
        snap = PortfolioSnapshot(
            equity=equity, available_cash=_free_cash(cash, self._reserved(), self.policy.quote_quantum),
            peak_equity=peak, realized_pnl_today=self.ledger.realized_net_since(day),
            realized_pnl_week=self.ledger.realized_net_since(week), positions=positions,
            seen_trade_ids=set(self._seen_trades))
        return snap, equity

    # ---- operator actions (journaled) ---------------------------------------------------------------------------
    def authorization_basis(self, genesis_allowed: frozenset[str] | None = None) -> tuple[int, str, list[str]]:
        """(journal head sequence, state fingerprint, problems). An authorization quotes the first two; any problem
        (history not loadable, projection different from this live state) means none can be granted."""
        if self.journal is None:
            raise ValueError("no journal")
        gi = self.genesis_identity()
        r = reconstruct(self.journal, gi, genesis_allowed)
        problems = load_eligible(self.journal, gi) + state_verified(r, self)
        seq, fp = head_fingerprint(self.journal, r)
        return seq, fp, problems

    def _operator_gate(self, actor: str, allowed: frozenset[str], action_id: str, bound_seq: int,
                       state_fp: str) -> None:
        if self.journal is None:
            raise ValueError("no journal")
        if not action_id or actor not in allowed:  # an empty allow-list authorizes nobody
            raise OperatorError("unauthorized")
        seq, fp, problems = self.authorization_basis(allowed)
        if problems:
            raise OperatorError("state_not_verified")
        if bound_seq != seq or state_fp != fp:
            raise OperatorError("stale_authorization")

    def _operator_commit(self, key: str, ev: jr.Evidence) -> bool:
        """True if this action was already committed identically (nothing to do); a conflicting retry raises."""
        unit = JournalUnit("operator", key, (ev,))
        known = next((e for e in (self.journal.entries if self.journal else []) if e.unit.unit_key == key
                      and e.unit.unit_type == "operator"), None)
        if known is not None:
            self._commit_unit(unit)  # identical: replayed; different: JournalConflict (the retry is refused)
            return True
        self._commit_unit(unit)
        return False

    def resume_entries(self, *, actor: str, allowed: frozenset[str], action_id: str, at: datetime, reason: str,
                       bound_seq: int, state_fingerprint: str) -> None:
        """Lift a halt. Needs an allow-listed actor, the journal head and state fingerprint the operator looked at
        (a changed state makes the authorization stale), a verified state and no unresolved integrity failure."""
        if at.utcoffset() is None:
            raise ValueError("an operator action needs a timezone-aware time")
        key = f"resume:{action_id}"
        halt_seq = self._last_halt_seq()
        if self._already(key):
            self._operator_commit(key, jr.operator_resume(key, actor, at, reason, bound_seq, state_fingerprint,
                                                          halt_seq))  # replay or conflict, decided by the journal
            return
        self._operator_gate(actor, allowed, action_id, bound_seq, state_fingerprint)
        if not self.halted:
            raise OperatorError("not_halted")
        if self.integrity_blocked:
            raise OperatorError("integrity_block_unresolved")
        self._operator_commit(key, jr.operator_resume(key, actor, at, reason, bound_seq, state_fingerprint, halt_seq))
        self.halted = False  # only after the evidence is committed

    def clear_integrity(self, *, actor: str, allowed: frozenset[str], action_id: str, at: datetime, reason: str,
                        bound_seq: int, state_fingerprint: str, examined: tuple[str, ...]) -> None:
        """A separate act from resuming: clear the integrity failures the operator examined (by identity). The ledger
        and fills must be consistent; only the failure reports themselves may remain."""
        if at.utcoffset() is None:
            raise ValueError("an operator action needs a timezone-aware time")
        key = f"integrity:{action_id}"
        ev = jr.integrity_clearance(key, actor, at, reason, bound_seq, state_fingerprint, examined)
        if self._already(key):
            self._operator_commit(key, ev)
            return
        self._operator_gate(actor, allowed, action_id, bound_seq, state_fingerprint)
        live = sorted(self._failure_id(rf) for rf in self.reporting_failures
                      if rf.kind == "accounting_integrity" and self._failure_id(rf) not in self._cleared)
        if not live or sorted(examined) != live:
            raise OperatorError("examined_mismatch")
        if any(not p.startswith("reporting:") for p in self.reconcile()):
            raise OperatorError("accounting_not_consistent")
        self._operator_commit(key, ev)
        self._cleared |= set(live)

    def _last_halt_seq(self) -> int:
        entries = self.journal.entries if self.journal else []
        return next((e.seq for e in reversed(entries) if e.unit.unit_type == "halt"), 0)

    def _already(self, key: str) -> bool:
        return self.journal is not None and any(e.unit.unit_key == key and e.unit.unit_type == "operator"
                                                for e in self.journal.entries)

    # ---- orders ----------------------------------------------------------------------------------------------
    def submit_entry(self, p: TradeProposal, mkt: MarketSnapshot, *, kind: OrderType, now: datetime,
                     marks: dict[str, Decimal], expires_at: datetime | None = None
                     ) -> tuple[RiskDecision, Order | None]:
        """Risk-check a long entry; if approved, create the entry order plus its stop-loss/take-profit orders."""
        if kind not in (OrderType.MARKET, OrderType.LIMIT):
            raise ValueError("an entry is a MARKET or LIMIT order")
        if self.cfg.sha256 != self._risk_config_sha256:
            raise ValueError("the risk configuration changed since the exchange was created")
        fp = proposal_fingerprint(p)
        if (prior := self._submissions.get(p.trade_id)) is not None:  # one trade id = one submission, ever
            if prior.fingerprint != fp:
                raise ContractError(f"trade id {p.trade_id} was already submitted with different content")
            return prior.decision.model_copy(deep=True), self.orders[prior.order_id] if prior.order_id else None
        snap, equity = self._valued(marks, now)  # the peak advances only inside the committed submission
        decision = evaluate(p, snap, mkt, self.cfg,
                            mode=self.mode, kill_switch=self.entries_blocked, now=now)
        violations = list(decision.violations)
        if any(o.symbol == p.symbol and o.side is Side.BUY and o.status in LIVE for o in self.orders.values()):
            violations.append("entry_order_already_pending")
        if self._orphaned_exit(p.symbol):  # its stop could not run beside the leftover order
            violations.append("legacy_orphaned_exit")
        # Prepare everything first; only then write (and undo the lot if any write fails).
        orders: list[Order] = []
        event = None
        if violations:
            decision = decision.model_copy(update={"approved": False, "violations": violations})
            event = RiskEvent(p.trade_id, now, tuple(violations))
        else:
            step, tick = mkt.rules.step_size, mkt.rules.tick_size
            entry = Order(f"{p.trade_id}:entry", p.symbol, Side.BUY, kind, p.proposed_position_size,
                          p.proposed_entry if kind is OrderType.LIMIT else None, step, tick, now, now, expires_at,
                          reserved_cash=decision.cash_required)
            orders = [entry] + [Order(f"{p.trade_id}:{suffix}", p.symbol, Side.SELL, k, p.proposed_position_size,
                                      level, step, tick, now, None, parent_id=entry.order_id)
                                for suffix, k, level in (("sl", OrderType.STOP_LOSS, p.proposed_stop_loss),
                                                         ("tp", OrderType.TAKE_PROFIT, p.proposed_take_profit))]
        sub = Submission(fp, decision.model_copy(deep=True), orders[0].order_id if orders else None,
                         event.event_id if event else None, now, self._peak, snap.peak_equity, equity,
                         tuple(sorted(marks.items())), self._risk_config_sha256)
        life = (Lifecycle(orders[0].order_id, p.symbol, snap.equity, risk_budget(snap.equity, self.cfg),
                          decision.risk_config_sha256, now) if orders else None)
        self._commit_submission(p, sub, orders, event, (mkt.rules.tick_size, mkt.rules.step_size), life)
        return decision, orders[0] if orders else None

    def _orphaned_exit(self, symbol: str) -> bool:
        """A partly filled exit still waiting on a flat symbol: only journals written before D-046 hold one."""
        pos = self.positions.get(symbol)
        return (pos is None or pos.qty == 0) and any(
            o.symbol == symbol and o.side is Side.SELL and o.status in LIVE and o.filled_qty > 0
            for o in self.orders.values())

    def _commit_submission(self, p: TradeProposal, sub: Submission, orders: list[Order], event: RiskEvent | None,
                           rules: tuple[Decimal, Decimal], life: Lifecycle | None = None) -> None:
        """Write a prepared submission all-or-nothing: registry, event, orders, seen-trade set and symbol rules."""
        n_events, old_rules = len(self.risk_events), self._rules.get(p.symbol)
        n_order_events = len(self.order_events.events)
        was_seen = p.trade_id in self._seen_trades
        old_peak = self._peak
        try:
            with self._unit("submission", p.trade_id) as extra:
                self._peak = sub.peak_after if sub.peak_after is not None else old_peak
                if event is not None:
                    record(self.risk_events, self._event_ids, event)
                for o in orders:
                    self.orders[o.order_id] = o
                    self._emit_created(o, sub.at, orders[0].order_id)
                if orders:
                    self._seen_trades.add(p.trade_id)
                    self._rules[p.symbol] = rules
                    extra.append(jr.symbol_rule(f"{p.trade_id}:rules", p.symbol, rules[0], rules[1]))
                if life is not None:
                    self._lifecycles[life.entry_order_id] = life
                    extra.append(jr.lifecycle(life.entry_order_id, life.symbol, life.submission_equity,
                                              life.submission_budget, life.risk_config_sha256, life.submitted_at))
                self._submissions[p.trade_id] = sub
                extra.append(jr.submission(p.trade_id, sub.fingerprint, sub.order_id is not None, sub.order_id,
                                           sub.event_id, sub.at, sub.peak_before, sub.peak_after, sub.equity_used,
                                           sub.marks_used, sub.risk_config_sha256, sub.decision.model_dump_json()))
        except BaseException:
            self._peak = old_peak
            forget_after(self.risk_events, self._event_ids, n_events)
            self.order_events.truncate_to(n_order_events)
            for o in orders:
                self.orders.pop(o.order_id, None)
            if not was_seen:
                self._seen_trades.discard(p.trade_id)
            if old_rules is None:
                self._rules.pop(p.symbol, None)
            else:
                self._rules[p.symbol] = old_rules
            self._submissions.pop(p.trade_id, None)
            if life is not None:
                self._lifecycles.pop(life.entry_order_id, None)
            raise

    def _emit(self, o: Order, etype: OrderEventType, at: datetime, /, **data: str) -> None:
        """Append one order event; the ordinal is the committed count of this order's events."""
        self.order_events.append(OrderEvent(o.order_id, etype, self.order_events.next_ordinal(o.order_id), at,
                                            tuple(sorted(data.items()))))

    def _emit_created(self, o: Order, at: datetime, lifecycle_id: str, actor: str = "submission") -> None:
        """The complete immutable definition: replay must not need the live order, its parent or any registry."""
        def when(t: datetime | None) -> str:
            return NULL if t is None else t.astimezone(UTC).isoformat()
        self._emit(o, OrderEventType.ORDER_CREATED, at, actor=actor, created_at=when(o.created_at),
                   expires_at=when(o.expires_at), initial_active_from=when(o.active_from), kind=str(o.kind),
                   lifecycle_id=lifecycle_id, original_qty=canonical_text(o.original_qty),
                   original_reserved_cash=canonical_text(o.reserved_cash), parent_id=o.parent_id or NULL,
                   price=NULL if o.price is None else canonical_text(o.price), side=str(o.side),
                   step_size=canonical_text(o.step_size), symbol=o.symbol, tick_size=canonical_text(o.tick_size))

    def _cancel_order(self, o: Order, reason: str, cause_ref: str, at: datetime, actor: str = "system") -> None:
        """Record the cancellation, then change the status (the event first, so a refused event leaves no status)."""
        self._emit(o, OrderEventType.ORDER_CANCELED, at, actor=actor, cause_ref=cause_ref,
                   filled_qty_at_cancel=canonical_text(o.filled_qty), reason=reason)
        o.status = Status.CANCELED

    def _undoing(self, orders: list[Order]) -> Callable[[], None]:
        """A local undo for a multi-order change: statuses, quantities and the order events written since."""
        saved, n = [(o, dict(vars(o))) for o in orders], len(self.order_events.events)

        def undo() -> None:
            for o, state in saved:
                vars(o).update(state)
            self.order_events.truncate_to(n)
        return undo

    @staticmethod
    def _who(action_id: str, actor: str, at: datetime) -> None:
        if not (isinstance(action_id, str) and action_id and isinstance(actor, str) and actor):
            raise ValueError("an action needs a non-empty action_id and actor")
        if at.utcoffset() is None:
            raise ValueError("an action needs a timezone-aware time")

    def cancel(self, order_id: str, *, action_id: str, at: datetime, actor: str, reason: str = "operator") -> None:
        """All or nothing. The action is identified by `action_id` (the cause reference of every event it writes),
        stamped with `at` and attributed to `actor`; there is no implicit time."""
        self._who(action_id, actor, at)
        o = self.orders[order_id]
        undo = self._undoing([o, *(c for c in self.orders.values() if c.parent_id == o.order_id)])
        try:
            with self._unit("cancel", f"{order_id}:{action_id}") as extra:
                n0 = len(self.order_events.events)
                if o.status in LIVE:
                    self._cancel_order(o, reason, action_id, at, actor)
                if o.side is Side.BUY and o.filled_qty == 0:  # nothing bought: exits protect nothing
                    self._cancel_children(o.order_id, "parent_unfilled", action_id, at, actor)
                elif o.side is Side.BUY and o.status is Status.CANCELED:  # remainder dropped: exits cover it
                    for c in self.orders.values():
                        if (c.parent_id == o.order_id and c.status in LIVE and c.filled_qty == 0
                                and c.qty != o.filled_qty):
                            self._emit(c, OrderEventType.ORDER_RESIZED, at, new_qty=canonical_text(o.filled_qty),
                                       old_qty=canonical_text(c.qty), reason="parent_partial_cancel")
                            c.qty = o.filled_qty
                if len(self.order_events.events) > n0:  # a no-op cancel leaves no unit and no action record
                    extra.append(jr.action(f"{order_id}:{action_id}", "cancel", actor, at, order_id))
        except BaseException:
            undo()
            raise

    def close_position(self, symbol: str, now: datetime, *, action_id: str, actor: str) -> Order:
        """Market-sell the whole position next bar. Every live order for the symbol (entry remainders and protective
        exits) is cancelled first, so nothing can add to the position or double-sell it. The close order is
        `close:<symbol>:<action_id>`: the same action returns the same order, and so does a manual close still live.
        Tick and step come from the held lifecycle's own entry order, never from the caller or the symbol registry.
        All or nothing."""
        self._who(action_id, actor, now)
        oid = f"close:{symbol}:{action_id}"
        if oid in self.orders:
            return self.orders[oid]
        pos = self.positions.get(symbol)
        if pos is None or pos.qty <= 0:
            raise ValueError(f"no position in {symbol}")
        for o in self.orders.values():
            if o.symbol == symbol and o.side is Side.SELL and o.kind is OrderType.MARKET and o.status in LIVE:
                return o
        entry = self.orders.get(pos.lifecycle_id)
        if entry is None:
            raise ValueError(f"the position in {symbol} has no entry order to take its rules from")
        live = [o for o in self.orders.values() if o.symbol == symbol and o.status in LIVE]
        order = Order(oid, symbol, Side.SELL, OrderType.MARKET, pos.qty, None, entry.step_size, entry.tick_size,
                      now, now)
        undo = self._undoing(live)
        try:
            with self._unit("manual_close", f"{symbol}:{action_id}") as extra:
                for o in live:
                    self._cancel_order(o, "manual_close", action_id, now, actor)
                self.orders[order.order_id] = order  # the unit's evidence needs it registered; undone on failure
                self._emit_created(order, now, entry.order_id, actor)
                extra.append(jr.action(f"{symbol}:{action_id}", "manual_close", actor, now, order.order_id))
        except BaseException:
            self.orders.pop(order.order_id, None)
            undo()
            raise
        return order

    def _cancel_children(self, parent_id: str, reason: str, cause_ref: str, at: datetime,
                         actor: str = "system") -> None:
        for o in self.orders.values():
            if o.parent_id == parent_id and o.status in LIVE:
                self._cancel_order(o, reason, cause_ref, at, actor)

    # ---- simulation ------------------------------------------------------------------------------------------
    def on_bar(self, bar: Bar) -> list[Fill]:
        """Apply one CLOSED bar. The bar is validated and given its canonical UTC identity first; a replay of a
        committed bar changes nothing, a conflicting replay, an older unseen bar or another timeframe is refused, all
        before anything is touched. Identity, checkpoint, binding and mark are published only when the whole bar
        succeeded, inside the same rollback boundary."""
        if not bar.closed:
            raise ValueError("an open candle cannot fill orders")
        ident = identify(bar)  # BarError: nothing exists yet, nothing was mutated
        if (known := self._bars.get(ident.key)) is not None:
            if known != ident.fingerprint:
                raise BarConflictError("bar key was already committed with different content")
            return []
        tf = Timeframe(bar.timeframe).value
        if self._bound_timeframe.get(bar.symbol, tf) != tf:
            raise BarOrderError("bar timeframe differs from the one this symbol has been fed")
        stream, opened = (bar.symbol, tf), bar.open_time.astimezone(UTC)
        if (last := self._checkpoint.get(stream)) is not None and opened < last:
            raise BarOrderError("bar is older than the last committed bar of its stream")
        gap = None if last is None else detect_gap(bar.symbol, tf, last, opened, Timeframe(tf).duration_ms, ident.key)
        bar = replace(bar, timeframe=tf, open_time=opened, close_time=bar.close_time.astimezone(UTC))  # caller's kept
        if bar.key != ident.key:
            raise BarError("bar identity is inconsistent")
        prev_checkpoint = self._checkpoint.get(stream)
        prev_bound = self._bound_timeframe.get(bar.symbol)
        prev_mark = self._marks.get(bar.symbol)
        restore = self._snapshot()
        try:
            with self._unit("bar", ident.key) as extra:
                fills = self._run_bar(bar)
                self._marks[bar.symbol] = bar.close  # publication: any of these four writes may fail, all undone below
                self._bars[ident.key] = ident.fingerprint
                self._checkpoint[stream] = opened
                if gap is not None:
                    self._record_gap(gap)
                self._bound_timeframe[bar.symbol] = tf
                extra.append(jr.bar(ident.key, ident.fingerprint, bar.symbol, tf, opened, bar.close))
            return fills
        except BaseException as exc:
            # whole-bar rollback: a failure after fill A and before fill B must not leave A applied
            restore()
            self._bars.pop(ident.key, None)  # it was unknown on entry
            self._put_back(self._checkpoint, stream, prev_checkpoint)
            self._put_back(self._bound_timeframe, bar.symbol, prev_bound)
            self._put_back(self._marks, bar.symbol, prev_mark)
            if isinstance(exc, NumericError):
                self.halted = True  # fail closed: no new entries until an operator resumes
                try:
                    with self._unit("halt", f"numeric_halt:{bar.key}"):
                        self._cancel_and_report(bar.close_time, bar.key, "numeric_halt")
                        self._record_numeric_halt(bar)
                except Exception as jexc:  # noqa: BLE001 - the halt stands (fail closed); the journal failure stays visible
                    self._note_diagnostic(bar.key, bar.key, f"journal_failed:{type(jexc).__name__}")
            raise

    @property
    def bar_gaps(self) -> tuple[BarGap, ...]:
        """Missing-bar observations so far (a read-only copy). Data quality: reconcile() ignores them."""
        return tuple(self._bar_gaps)

    def _record_gap(self, gap: BarGap) -> None:
        known = self._gap_ids.get(gap.gap_id)
        if known is None:
            self._gap_ids[gap.gap_id] = gap.fingerprint
            self._bar_gaps.append(gap)
        elif known != gap.fingerprint:
            raise BarConflictError("gap was already recorded with different content")

    @staticmethod
    def _put_back(table: dict[Any, Any], key: Any, old: Any) -> None:
        """Return one registry entry to what it was (absent stays absent). Touches the table only if the write really
        happened, so a table that refused the write is not asked to take a second one."""
        if old is None:
            table.pop(key, None)
        elif table.get(key) != old:
            table[key] = old

    def _snapshot(self) -> Callable[[], None]:
        """Capture everything a bar can change and return an undo. Restores IN PLACE, so Order/Pos objects that callers
        hold stay the live objects (no swapping for copies). Only on_bar mutates these between snapshot and undo."""
        orders = [(o, dict(vars(o))) for o in self.orders.values()]
        positions = {k: (v, v.qty, v.cost, v.entry_fees, v.lifecycle_id) for k, v in self.positions.items()}
        budget_keys = set(self._fill_budgets)
        n_entries, n_fills, n_events = len(self.ledger.entries), len(self.fills), len(self.risk_events)
        n_failures, n_gaps = len(self.reporting_failures), len(self._bar_gaps)
        n_order_events = len(self.order_events.events)

        def undo() -> None:
            for o, state in orders:
                vars(o).update(state)
            self.positions.clear()
            for k, (v, qty, cost, fees, life) in positions.items():
                v.qty, v.cost, v.entry_fees, v.lifecycle_id = qty, cost, fees, life
                self.positions[k] = v
            for key in set(self._fill_budgets) - budget_keys:  # exactly the keys this bar added
                del self._fill_budgets[key]
            for e in self.ledger.entries[n_entries:]:
                del self.ledger._by_id[e.entry_id]
            del self.ledger.entries[n_entries:], self.fills[n_fills:]
            forget_after(self.risk_events, self._event_ids, n_events)
            self.order_events.truncate_to(n_order_events)
            del self.reporting_failures[n_failures:]
            for g in self._bar_gaps[n_gaps:]:  # exactly the gap ids this bar added
                self._gap_ids.pop(g.gap_id, None)
            del self._bar_gaps[n_gaps:]
        return undo

    def _run_bar(self, bar: Bar) -> list[Fill]:
        if self.entries_blocked:  # a halt (also a numeric one) or an integrity block: nothing may buy
            self._cancel_and_report(bar.close_time, bar.key, "entries_blocked_at_bar_start")
        capacity = _fr(bar.volume) * _fr(self.participation)  # exact: the cap need not sit on a step
        out: list[Fill] = []
        todo = sorted((o for o in self.orders.values() if o.symbol == bar.symbol and o.status in LIVE),
                      key=lambda o: (PRIORITY[o.kind], o.created_at, o.order_id))
        for o in todo:
            if o.status not in LIVE or o.active_from is None or o.active_from > bar.open_time:
                continue
            if o.side is Side.BUY and self.entries_blocked:  # a cancellation that failed must not let it fill
                continue
            if o.expires_at is not None and bar.open_time >= o.expires_at:
                self._emit(o, OrderEventType.ORDER_EXPIRED, bar.close_time, bar_key=bar.key,
                           expires_at=o.expires_at.astimezone(UTC).isoformat())
                o.status = Status.EXPIRED
                if o.side is Side.BUY and o.filled_qty == 0:
                    self._cancel_children(o.order_id, "parent_unfilled", bar.key, bar.close_time)
                continue
            raw = fill_price(o.side, o.kind, o.price, bar, Decimal(0))
            if raw is None:
                continue
            slips = o.kind in (OrderType.MARKET, OrderType.STOP_LOSS)
            price = self.policy.fill_price(o.side, raw, self.cfg.slippage_bps, o.tick_size, slips)
            pos = self.positions.setdefault(o.symbol, Pos())
            wanted = _fr(pos.qty if o.side is Side.SELL else o.remaining)
            qty = floor_to_step(min(_fr(o.remaining), capacity, wanted), o.step_size)
            if qty <= 0:
                continue
            refused, budget = self._entry_violations(o, qty, price, bar) if o.side is Side.BUY else ([], ZERO)
            if refused:
                record(self.risk_events, self._event_ids, RiskEvent(
                    o.order_id, bar.close_time, tuple(sorted(refused)), "execution", bar.key,
                    EventType.ENTRY_REFUSED_AT_FILL))
                self.cancel(o.order_id, action_id=bar.key, at=bar.close_time, actor="system",
                            reason="refused_at_fill")  # the remainder is dropped for good
                continue
            f = self._apply(o, qty, price, bar)
            if f is not None and o.side is Side.BUY:
                self._note_budget(f.fill_id, budget)  # the exact budget that authorized this fill
            if f is not None and o.kind is OrderType.STOP_LOSS:
                self._record_stop_gap_loss(o, bar, f)
            if f is not None:
                capacity -= _fr(qty)
                out.append(f)
        return out

    def _note_budget(self, fill_id: str, budget: Decimal) -> None:
        known = self._fill_budgets.setdefault(fill_id, budget)
        if known != budget:
            raise ContractError(f"fill {fill_id} already has a different execution budget")

    def _record_stop_gap_loss(self, stop: Order, bar: Bar, final: Fill) -> None:
        """Record only (owner decision: no automatic halt, never blocks or reverses the exit). Whatever goes wrong
        while REPORTING is caught and kept in `reporting_failures`; the stop fill itself always stands.
        - diagnostic failure (building or recording the event): noted, nothing else changes.
        - accounting-integrity failure (ledger and fills disagree, exit not tied to its entry): noted, which blocks
          new entries (`integrity_blocked`; resume() refuses), and reconcile() reports it. No loss figure is claimed.
        Only Exception is caught: KeyboardInterrupt, SystemExit and the like still propagate and undo the bar."""
        if self.positions[stop.symbol].qty != 0 or stop.parent_id is None:
            return
        try:
            if (event := self._stop_gap_event(stop.parent_id, bar, final)) is not None:
                record(self.risk_events, self._event_ids, event)
        except AccountingIntegrityError as exc:
            self.reporting_failures.append(ReportingFailure("accounting_integrity", stop.parent_id, bar.key, exc.code))
            self._cancel_and_report(bar.close_time, bar.key, "integrity_block")
        except Exception as exc:  # noqa: BLE001 - a diagnostic must never reverse a valid protective exit
            self.reporting_failures.append(ReportingFailure("diagnostic", stop.parent_id, bar.key, type(exc).__name__))

    def _stop_gap_event(self, entry_id: str, bar: Bar, final: Fill) -> RiskEvent | None:
        """The event for a lifecycle a stop just flattened, or None when its posted net loss is within the budget
        approved at submission. Nothing is mutated here. Net loss = cash paid on entries minus cash received on exits,
        read from the ledger lines actually posted (every fee counted once) and checked against the fills."""
        life = self._lifecycles.get(entry_id)
        if life is None:
            raise AccountingIntegrityError("no_lifecycle_evidence")
        kids = {c.order_id for c in self.orders.values() if c.parent_id == entry_id}  # stop and take-profit only
        buys = [f for f in self.fills if f.side is Side.BUY and f.order_id == entry_id]
        sells = [f for f in self.fills if f.side is Side.SELL and f.order_id in kids]
        if sum((exact(f.qty) for f in buys), Fraction(0)) != sum((exact(f.qty) for f in sells), Fraction(0)):
            raise AccountingIntegrityError("exit_quantity_mismatch")
        cash = Fraction(0)
        for f in buys + sells:
            posted = self.ledger._by_id.get(f.fill_id)  # noqa: SLF001
            if posted is None:
                raise AccountingIntegrityError("no_ledger_entry")
            moved = sum((exact(x.debit) - exact(x.credit) for x in posted.lines if x.account == CASH), Fraction(0))
            gross = exact(self.policy.gross(f.side, f.qty, f.price))
            if moved != (gross - exact(f.fee) if f.side is Side.SELL else -(gross + exact(f.fee))):
                raise AccountingIntegrityError("ledger_cash_mismatch")
            cash += moved
        loss = -cash
        if not loss > exact(life.submission_budget):  # strictly more than approved; equal is within budget
            return None
        if any(f.fill_id not in self._fill_budgets for f in buys):
            raise AccountingIntegrityError("no_execution_budget")
        evidence = tuple(sorted({
            "accounting_rules": RULES,
            "entry_execution_budgets": ",".join(canonical_text(self._fill_budgets[f.fill_id]) for f in buys),
            "final_stop_fill": final.fill_id,
            "net_loss": canonical_text(to_decimal(loss)),
            "policy_fingerprint": self.policy.fingerprint,
            "risk_config_sha256": life.risk_config_sha256,
            "submission_budget": canonical_text(life.submission_budget),
            "submission_equity": canonical_text(life.submission_equity)}.items()))
        return RiskEvent(entry_id, bar.close_time, ("stop_gap_loss_exceeds_budget",), "execution", bar.key,
                         EventType.STOP_GAP_LOSS, evidence)

    def _entry_violations(self, o: Order, qty: Decimal, price: Decimal, bar: Bar) -> tuple[list[str], Decimal]:
        """Re-run the shared M4 portfolio rules for THIS fill: actual rounded price, the combined resulting position,
        current cash and marks. Nothing here changes state, so a refusal leaves no trace except the event."""
        pol, cfg = self.policy, self.cfg
        pos = self.positions[o.symbol]
        gross = pol.gross(Side.BUY, qty, price)
        fee = pol.fee(gross, cfg.taker_fee_rate)
        everyone, others, unmarked = [], [], []
        cash = _fr(self.cash)
        equity_f = cash
        for sym, p in self.positions.items():
            if p.qty > 0:
                mark = price if sym == o.symbol else self._marks.get(sym)
                if mark is None:  # never guess another symbol's value from its cost
                    unmarked.append(f"missing_mark:{sym}")
                    continue
                value = _fr(p.qty) * _fr(mark)
                equity_f += value
                entry = Position(symbol=sym, notional=_dec(value), unrealized_pnl=_dec(value - _fr(p.cost)))
                everyone.append(entry)
                if sym != o.symbol:
                    others.append(entry)
        equity = _dec(equity_f)
        own_hold = _fr(o.reserved_cash) * _fr(o.remaining) / _fr(o.qty)
        free = _free_cash(cash, self._reserved() - own_hold, pol.quote_quantum)
        day = bar.close_time.astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
        week = day - timedelta(days=day.weekday())
        common = dict(equity=equity, available_cash=free, peak_equity=max(self._peak, equity),
                      realized_pnl_today=self.ledger.realized_net_since(day),
                      realized_pnl_week=self.ledger.realized_net_since(week))
        pf_all = PortfolioSnapshot(**common, positions=everyone)
        pf_others = PortfolioSnapshot(**common, positions=others)
        stop = next((c for c in self.orders.values()
                     if c.parent_id == o.order_id and c.kind is OrderType.STOP_LOSS), None)
        v = unmarked + cash_violations(add(gross, fee), free)
        v += exposure_violations(o.symbol, _dec(_fr(add(pos.qty, qty)) * _fr(price)), pf_others, cfg)
        v += loss_limit_violations(pf_all, cfg)
        budget = risk_budget(equity, cfg)  # computed once: the same number decides the check and is kept as evidence
        if stop is None or stop.price is None:
            return v + ["no_stop_loss"], budget
        # fees carried by what is held (not by what already left) plus this fill's fee
        return v + stop_risk_violations(add(pos.cost, gross), add(pos.entry_fees, fee), add(pos.qty, qty), stop.price,
                                        cfg.taker_fee_rate, budget), budget

    def _apply(self, o: Order, qty: Decimal, price: Decimal, bar: Bar) -> Fill | None:
        """Prepare, validate, then commit. Every number is computed and bounds-checked before any state changes, so a
        refusal (NumericError) leaves the order, position, ledger and fills exactly as they were."""
        pol, fee_rate = self.policy, self.cfg.taker_fee_rate
        fill_id = f"{o.order_id}:{bar.key}"
        pos = self.positions[o.symbol]
        gross = pol.gross(o.side, qty, price)
        fee = pol.fee(gross, fee_rate)
        lines: tuple[Line, ...]
        removed: Decimal | None = None
        allocated: Decimal | None = None
        if o.side is Side.BUY:  # lifecycle: a BUY from flat opens it, a further BUY must belong to the held one
            if pos.qty == 0 and pos.lifecycle_id == "":
                life = o.order_id
            elif pos.qty > 0 and pos.lifecycle_id == o.order_id:
                life = pos.lifecycle_id
            else:
                raise LifecycleError("entry fill does not belong to the held lifecycle")
        elif pos.qty > 0 and pos.lifecycle_id and (o.parent_id is None or o.parent_id == pos.lifecycle_id):
            life = pos.lifecycle_id  # exits never infer it from the symbol
        else:
            raise LifecycleError("exit fill does not belong to the held lifecycle")
        if o.side is Side.BUY:
            new_qty, new_cost = add(pos.qty, qty), pol.check_amount(add(pos.cost, gross), "position cost")
            new_fees = pol.check_amount(add(pos.entry_fees, fee), "entry fee pool")
            outlay = add(gross, fee)
            if outlay > self.cash:  # reservation should prevent this; fail safe, never overdraw
                self._cancel_order(o, "overdraw", f"attempt:{fill_id}", bar.close_time)  # no fill was applied
                self._cancel_children(o.order_id, "overdraw", f"attempt:{fill_id}", bar.close_time)
                return None
            lines = (Line(asset(o.symbol), debit=gross), Line(FEES, debit=fee), Line(CASH, credit=outlay))
        else:
            removed = pol.removed_cost(pos.cost, qty, pos.qty)
            new_qty, new_cost = sub(pos.qty, qty), sub(pos.cost, removed)
            allocated, new_fees = pol.split_entry_fee(pos.entry_fees, qty, pos.qty)  # the exited share; what stays held
            pnl = sub(gross, removed)
            lines = (Line(CASH, debit=sub(gross, fee)), Line(FEES, debit=fee), Line(asset(o.symbol), credit=removed),
                     Line(REALIZED, debit=sub(ZERO, pnl) if pnl < 0 else ZERO, credit=pnl if pnl > 0 else ZERO))
            lines = tuple(x for x in lines if x.debit or x.credit)
        pol.check_amount(add(self.cash, *(sub(x.debit, x.credit) for x in lines if x.account == CASH)), "cash")
        meta = fill_meta(fill_id=fill_id, order_id=o.order_id, lifecycle_id=life, symbol=o.symbol, side=str(o.side),
                         qty=qty, price=price, gross=gross, fee=fee, bar_key=bar.key,
                         policy_fingerprint=pol.fingerprint, removed_cost=removed,
                         allocated_entry_fee=allocated)  # already-prepared amounts, no new rounding
        if not self.ledger.post(Entry(fill_id, bar.close_time, f"{o.side} {qty} {o.symbol} @ {price}", lines, meta)):
            return None  # this fill was already applied
        pos.qty, pos.cost, pos.entry_fees = new_qty, new_cost, new_fees  # commit: nothing below can fail
        pos.lifecycle_id = life if new_qty > 0 else ""  # the journal kept it; the live position forgets it when flat
        o.filled_qty = add(o.filled_qty, qty)
        o.status = Status.FILLED if o.remaining <= 0 or o.remaining < o.step_size else Status.PARTIALLY_FILLED
        if o.status is Status.FILLED:  # order-status-v1: a residual below one step is dust, terminal and recorded
            o.terminal_reason, o.residual_qty = ("COMPLETE", ZERO) if o.remaining <= 0 else ("DUST", o.remaining)
        fill = Fill(fill_id, o.order_id, o.symbol, o.side, qty, price, fee, bar.close_time)
        self.fills.append(fill)
        if o.side is Side.BUY:
            for c in self.orders.values():  # arm protective orders from the NEXT bar (intra-bar order is unknown)
                if c.parent_id == o.order_id and c.active_from is None:
                    c.active_from = bar.close_time
            if o.status is Status.FILLED:
                o.reserved_cash = ZERO
        elif pos.qty == 0:  # flat: cancel every order still waiting
            for c in self.orders.values():
                if c.symbol == o.symbol and c.status in LIVE:  # also the exit that emptied it, if partly filled
                    self._cancel_order(c, "sibling_flat", fill_id, bar.close_time)
        return fill

    # ---- audit -----------------------------------------------------------------------------------------------
    def reconcile(self) -> list[str]:
        """Replay every fill from scratch and compare with live positions and ledger balances. Empty list = clean."""
        problems: list[str] = []
        if self.policy.fingerprint != self._policy_fp:
            return ["numeric: policy_mismatch"]
        problems.extend(f"reporting: {rf.kind}" if rf.kind in ("diagnostic", "accounting_integrity")
                        else "reporting: unknown_failure"  # fixed catalog only: no subject, bar key or message
                        for rf in self.reporting_failures)  # a failed report is never silent
        view = self._ledger_view()
        if view is None:  # one fixed finding; no ledger-derived number is used below
            problems.append("ledger: invalid_amount")
        elif not view.balanced:
            problems.append("ledger: unbalanced")
        fills_ok = True
        if self._fill_shape_problem():
            problems.append("fills: invalid_fill_values")
            fills_ok = False
        else:
            try:
                replay, cash, buy_fees, sell_fees, allocated, pnl_fills = self._replay_fills(problems)
            except (NumericError, ExactArithmeticError):  # the expected replay failures; anything else propagates
                problems.append("fills: replay_failed")
                fills_ok = False
        if not fills_ok:  # nothing derived from the fills is trusted: only checks on ledger and live state remain
            for sym, live in self.positions.items():
                if live.qty == 0 and live.entry_fees != 0:
                    problems.append("positions: flat_fee_residue")
                if view is not None and view.balance(asset(sym)) != live.cost:
                    problems.append("ledger: asset_cost_mismatch")
            problems.extend(self._journal_problems(None, view))
            return problems
        if view is not None and cash != view.balance(CASH):
            problems.append("fills: cash_mismatch")
        all_fees = add(buy_fees, sell_fees)
        if view is not None and view.balance(FEES) != all_fees:
            problems.append("fills: fee_total_mismatch")
        held_pool = total(p.entry_fees for p in replay.values())
        if buy_fees != add(allocated, held_pool):
            problems.append("fills: entry_fee_pool_mismatch")
        buy_ids = {f.fill_id for f in self.fills if f.side is Side.BUY}
        if set(self._fill_budgets) != buy_ids:
            problems.append("fills: budget_set_mismatch")
        for sym in set(replay) | set(self.positions):
            r, live = replay.get(sym, Pos()), self.positions.get(sym, Pos())
            for code, mine, theirs in (("quantity_mismatch", r.qty, live.qty), ("cost_mismatch", r.cost, live.cost),
                                       ("fee_pool_mismatch", r.entry_fees, live.entry_fees),
                                       ("lifecycle_mismatch", r.lifecycle_id, live.lifecycle_id)):
                if mine != theirs:
                    problems.append(f"positions: {code}")  # no symbol, amount or lifecycle id in the message
            if live.qty == 0 and live.entry_fees != 0:
                problems.append("positions: flat_fee_residue")
            if view is not None and view.balance(asset(sym)) != live.cost:
                problems.append("ledger: asset_cost_mismatch")
        problems.extend(self._journal_problems((replay, cash, all_fees, allocated, pnl_fills), view))
        return problems

    def _ledger_view(self) -> _LedgerView | None:
        """Every stored account balance, computed exactly and all at once; None when any stored amount is invalid, so no
        partial ledger number can escape. Only the ledger's own fixed-text error is caught."""
        try:
            balanced = self.ledger.is_balanced()
            accounts = sorted({x.account for e in self.ledger.entries for x in e.lines if isinstance(x.account, str)})
            return _LedgerView(balanced, tuple((a, self.ledger.balance(a)) for a in accounts))
        except LedgerError:
            return None


    def _replay_fills(self, problems: list[str]) -> tuple[dict[str, Pos], Decimal, Decimal, Decimal, Decimal, Decimal]:
        """The fill replay: (positions, cash, buy fees, sell fees, allocated entry fees, gross realized P&L). May raise
        NumericError; reconcile() turns that into one fixed finding and stops trusting anything derived from fills."""
        replay: dict[str, Pos] = {}
        cash = self.initial_cash
        buy_fees = sell_fees = allocated = pnl_fills = ZERO
        for n, f in enumerate(self.fills):  # n: a safe ordinal in the fill list, not an identity
            p = replay.setdefault(f.symbol, Pos())
            gross = self.policy.gross(f.side, f.qty, f.price)
            if f.fee != self.policy.fee(gross, self.cfg.taker_fee_rate):
                problems.append(f"fills: fee_policy_mismatch@{n}")
            if f.side is Side.BUY:
                if p.qty == 0:
                    p.lifecycle_id = f.order_id  # a BUY from flat opens the lifecycle named by its entry order
                p.qty, p.cost, cash = add(p.qty, f.qty), add(p.cost, gross), sub(cash, add(gross, f.fee))
                p.entry_fees, buy_fees = add(p.entry_fees, f.fee), add(buy_fees, f.fee)
                life = self._lifecycles.get(f.order_id)
                if life is None or life.symbol != f.symbol:  # never inferred from the symbol alone
                    problems.append(f"fills: lifecycle_unknown@{n}")
                if f.fill_id not in self._fill_budgets:
                    problems.append(f"fills: budget_missing@{n}")
            else:
                removed = self.policy.removed_cost(p.cost, f.qty, p.qty)
                share, p.entry_fees = self.policy.split_entry_fee(p.entry_fees, f.qty, p.qty)
                allocated, sell_fees = add(allocated, share), add(sell_fees, f.fee)
                pnl_fills = add(pnl_fills, sub(gross, removed))  # gross realized (fees are separate)
                parent = self.orders[f.order_id].parent_id if f.order_id in self.orders else None
                if parent is not None and parent not in self._lifecycles:
                    problems.append(f"fills: exit_lifecycle_unknown@{n}")
                p.qty, p.cost, cash = sub(p.qty, f.qty), sub(p.cost, removed), add(cash, sub(gross, f.fee))
                if p.qty == 0:
                    p.lifecycle_id = ""
        return replay, cash, buy_fees, sell_fees, allocated, pnl_fills

    def _fill_shape_problem(self) -> bool:
        """True when some fill has a value the numeric policy would not refuse (it checks grids and bounds, not sense):
        a zero or negative quantity or price, a negative or non-finite fee, a wrong type, an unknown side."""
        def number(x: object, *, positive: bool) -> bool:
            return _expandable(x) and (x > 0 if positive else x >= 0)  # type: ignore[operator]

        def text(x: object) -> bool:
            return isinstance(x, str) and x != ""
        return any(not (text(f.fill_id) and text(f.order_id) and text(f.symbol) and isinstance(f.side, Side)
                        and number(f.qty, positive=True) and number(f.price, positive=True)
                        and number(f.fee, positive=False)) for f in self.fills)

    def _journal_problems(self, fill_totals: tuple[dict[str, Pos], Decimal, Decimal, Decimal, Decimal] | None,
                          view: _LedgerView | None) -> list[str]:
        """Independent journal replay and its cross-checks. Fixed messages only (no ids, memo text or amounts).
        Identity checks always run; economic comparisons run only when the journal itself verified. Read-only."""
        out: list[str] = []
        state = replay_journal(self.ledger.entries, self.policy, self.cfg.taker_fee_rate)
        out.extend(f"journal: {p}" for p in state.problems)
        seen: dict[str, Fill] = {}
        for f in self.fills:  # the fill list is checked on its own: a repeated id is never a second economic event
            if not isinstance(f.fill_id, str):
                out.append("fills: invalid_fill_identity")
            elif f.fill_id in seen:
                out.append("fills: duplicate_fill_id" if seen[f.fill_id] == f else "fills: conflicting_fill_id")
            else:
                seen[f.fill_id] = f
        entries: dict[str, Entry] = {}
        for e in self.ledger.entries:
            if e.entry_id != "deposit:initial":
                entries.setdefault(e.entry_id, e)
        if set(seen) - set(entries):
            out.append("journal: fill_without_entry")
        if set(entries) - set(seen):
            out.append("journal: entry_without_fill")
        elif set(entries) == set(seen) and list(entries) != list(seen):
            out.append("journal: entry_order_differs")
        if not state.verified:
            out.append("journal: comparison_skipped")
            return out
        for fid, f in (seen.items() if fill_totals is not None else ()):  # fill values are used only when trusted
            m = dict(entries[fid].meta) if fid in entries else {}
            if fid in entries and (m["order_id"], m["symbol"], m["side"], m["qty"], m["price"], m["fee"]) != (
                    f.order_id, f.symbol, str(f.side), canonical_text(f.qty), canonical_text(f.price),
                    canonical_text(f.fee)):
                out.append("journal: entry_fill_disagree")
        ledger_pnl = sub(ZERO, view.balance(REALIZED)) if view is not None else ZERO  # profit is a credit
        replay, cash, fees, allocated, pnl = fill_totals if fill_totals is not None else ({}, ZERO, ZERO, ZERO, ZERO)
        trusted = fill_totals is not None  # fill-derived numbers are compared only when the fill replay completed
        for label, journal, others in (
                ("cash", state.cash, ((("ledger", view.balance(CASH)),) if view else ())
                 + ((("fills", cash),) if trusted else ())),
                ("fees", state.total_fees, ((("ledger", view.balance(FEES)),) if view else ())
                 + ((("fills", fees),) if trusted else ())),
                ("realized pnl", state.realized_pnl,
                 ((("ledger", ledger_pnl),) if view else ()) + ((("fills", pnl),) if trusted else ())),
                ("allocated entry fees", state.allocated_entry_fees, (("fills", allocated),) if trusted else ())):
            code = label.replace(' ', '_')
            out.extend(f"journal: {src}_{code}_mismatch" for src, value in others if value != journal)
        jpos = {p.symbol: (p.qty, p.cost, p.entry_fee_pool, p.lifecycle_id) for p in state.positions}
        tables = ((("fills", replay),) if trusted else ()) + (("live", self.positions),)
        for sym in set(jpos) | set(replay) | set(self.positions):
            j = jpos.get(sym, (ZERO, ZERO, ZERO, ""))
            for src, table in tables:
                p = table.get(sym, Pos())
                if (p.qty, p.cost, p.entry_fees, p.lifecycle_id) != j:
                    out.append(f"journal: {src}_position_mismatch")
        return out
