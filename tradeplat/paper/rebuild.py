"""Rebuild a writing PaperExchange from its journal (M5-G4-C-J8).

Everything comes from committed evidence; nothing is guessed. The result must pass three independent checks before it
is returned: the history is loadable (`load_eligible`), the independent projection equals the rebuilt state
(`state_verified`) and the exchange's own `reconcile()` is clean (only report-level findings may remain). Any problem
raises RebuildError and leaves the journal untouched: no writer epoch is taken until everything has passed.
A halt or an integrity block stays in force; only an operator act (resume_entries / clear_integrity) lifts it.
"""
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from tradeplat.core.config import RiskConfig, TradingMode
from tradeplat.core.schemas import RiskDecision
from tradeplat.paper.events import EventType, RiskEvent, record
from tradeplat.paper.exchange import (
    Fill,
    Lifecycle,
    Order,
    PaperExchange,
    ReportingFailure,
    Status,
    Submission,
    _dec,
)
from tradeplat.paper.fills import OrderType, Side
from tradeplat.paper.gaps import BarGap
from tradeplat.paper.journal import GenesisIdentity, InMemoryJournal
from tradeplat.paper.ledger import Entry, Ledger, Line
from tradeplat.paper.numeric import NumericPolicy
from tradeplat.paper.order_events import NULL, OrderEvent, OrderEventType
from tradeplat.paper.readmodel import _initial_cash
from tradeplat.paper.recovery import load_eligible, reconstruct, state_verified


class RebuildError(ValueError):
    """The journal cannot be turned back into a trustworthy exchange. `problems` are fixed codes, never raw text."""

    def __init__(self, problems: list[str]) -> None:
        super().__init__("; ".join(problems))
        self.problems = problems


def _t(s: str) -> datetime:
    return datetime.fromisoformat(s).astimezone(UTC)


def _opt_t(s: str) -> datetime | None:
    return None if s == NULL else _t(s)


def _load_evidence(ex: PaperExchange, journal: InMemoryJournal) -> None:
    ex.ledger = Ledger()
    for en in journal.entries:
        for ev in en.unit.evidence:
            rec, st = ev.record, ev.stream
            if st == "ledger_entry":
                ex.ledger.post(Entry(rec[1], _t(rec[2]), rec[3],
                                     tuple(Line(a, Decimal(d), Decimal(c)) for a, d, c in rec[4]),
                                     tuple((k, v) for k, v in rec[5])))
            elif st == "fill":
                ex.fills.append(Fill(rec[1], rec[2], rec[3], Side(rec[4]), Decimal(rec[5]), Decimal(rec[6]),
                                     Decimal(rec[7]), _t(rec[8])))
            elif st == "fill_budget":
                ex._fill_budgets[rec[1]] = Decimal(rec[2])
            elif st == "order_event":
                ex.order_events.append(OrderEvent(rec[3], OrderEventType(rec[4]), rec[5], _t(rec[6]),
                                                  tuple((a, b) for a, b in rec[7])))
            elif st == "risk_event":
                e = RiskEvent(rec[4], _t(rec[7]), tuple(rec[8]), rec[5], rec[6], EventType(rec[3]),
                              tuple((a, b) for a, b in rec[9]))
                if e.event_id != rec[1] or e.fingerprint != rec[2]:
                    raise RebuildError(["risk_event:identity"])
                record(ex.risk_events, ex._event_ids, e)
            elif st == "lifecycle":
                ex._lifecycles[rec[1]] = Lifecycle(rec[1], rec[2], Decimal(rec[3]), Decimal(rec[4]), rec[5], _t(rec[6]))
            elif st == "submission":
                ex._submissions[rec[1]] = Submission(
                    rec[2], RiskDecision.model_validate_json(rec[12]), rec[4], rec[5], _t(rec[6]),
                    None if rec[7] is None else Decimal(rec[7]), None if rec[8] is None else Decimal(rec[8]),
                    None if rec[9] is None else Decimal(rec[9]), tuple((s, Decimal(p)) for s, p in rec[10]), rec[11])
                if rec[3]:
                    ex._seen_trades.add(rec[1])
            elif st == "symbol_rule":
                ex._rules[rec[2]] = (Decimal(rec[3]), Decimal(rec[4]))
            elif st == "bar":
                ex._bars[rec[1]] = rec[2]
                ex._bound_timeframe.setdefault(rec[3], rec[4])
            elif st == "bar_gap":
                g = BarGap(rec[1], rec[3], rec[4], rec[5], _t(rec[6]), rec[7], rec[8])
                if g.fingerprint != rec[2]:
                    raise RebuildError(["bar_gap:identity"])
                ex._gap_ids[g.gap_id] = g.fingerprint
                ex._bar_gaps.append(g)
            elif st == "reporting_failure":
                ex.reporting_failures.append(ReportingFailure(rec[1], rec[2], rec[3], rec[4]))


def _build_orders(ex: PaperExchange, journal: InMemoryJournal, projections: dict[str, Any]) -> None:
    for e in ex.order_events.events:
        if e.kind is not OrderEventType.ORDER_CREATED:
            continue
        d, p = dict(e.data), projections[e.order_id]
        side = Side(d["side"])
        status = Status(p.status)
        reserved = Decimal(d["original_reserved_cash"])
        o = Order(e.order_id, d["symbol"], side, OrderType(d["kind"]), _dec(p.effective_qty),
                  None if d["price"] == NULL else Decimal(d["price"]), Decimal(d["step_size"]),
                  Decimal(d["tick_size"]), _t(d["created_at"]), p.active_from, _opt_t(d["expires_at"]),
                  None if d["parent_id"] == NULL else d["parent_id"],
                  Decimal(0) if side is Side.BUY and status is Status.FILLED else reserved,
                  _dec(p.filled_qty), status, Decimal(d["original_qty"]), p.terminal_reason, _dec(p.residual_qty))
        ex.orders[o.order_id] = o


def rebuild_exchange(journal: InMemoryJournal, cfg: RiskConfig, policy: NumericPolicy, *, participation: Decimal,
                     allowed: frozenset[str], mode: TradingMode = TradingMode.PAPER) -> PaperExchange:
    """`allowed` is the operator allow-list (QUANT_OPERATOR_IDS) and has no default on purpose: without it a resume
    by anyone would lift a halt. An empty set authorizes nobody, so any resume in the history refuses the rebuild."""
    if not journal.entries:
        raise RebuildError(["history:empty"])
    cash = _initial_cash(journal)
    gi = GenesisIdentity(cfg.sha256, policy.fingerprint, cash, str(mode), participation)
    if (bad := load_eligible(journal, gi)):
        raise RebuildError(bad)
    r = reconstruct(journal, gi, allowed)
    if r.problems:
        raise RebuildError(list(r.problems))
    deposit_at = _t(journal.entries[0].unit.evidence[0].record[2])
    ex = PaperExchange(cfg, cash, deposit_at, policy, participation=participation, mode=mode)
    try:
        _load_evidence(ex, journal)
        _build_orders(ex, journal, r.orders)
    except RebuildError:
        raise
    except (ValueError, KeyError, IndexError, TypeError, ArithmeticError):  # e.g. a record of another format
        raise RebuildError(["evidence:unreadable"]) from None
    ex._peak, ex.halted = r.peak, r.halted
    ex._marks = {s: p for s, (p, _) in r.marks.items()}
    ex._checkpoint = dict(r.checkpoints)
    ex._cleared = set(r.cleared_ids)
    problems: list[str] = []
    ex.positions = ex._replay_fills(problems)[0]
    ex.journal = journal  # attached for the checks; no writer epoch is taken until they pass
    problems += state_verified(r, ex) + [p for p in ex.reconcile() if not p.startswith("reporting:")]
    if problems:
        ex.journal = None
        raise RebuildError(problems)
    ex._epoch = journal.take_over(journal.epoch)
    return ex
