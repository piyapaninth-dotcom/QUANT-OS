"""Journal-driven recovery verification (M5-G4-C-J3). Pure: reads only a journal's evidence, never the live exchange,
and builds a projection of the state from it. Three separate questions, never merged:

* load_eligible    - the history itself is sound (chain, genesis, deposit, evidence identity, ordinals).
* state_verified   - the projection is internally consistent AND equals a given live state.
* may_resume_entries - new entries could be allowed now. It NEVER clears a halt or an integrity block by itself:
  resuming is an explicit operator act (J4). Protective exits depend only on the first two.
"""
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from tradeplat.core.decimals import canonical_text
from tradeplat.core.timeframes import Timeframe
from tradeplat.paper.fills import Side
from tradeplat.paper.journal import GenesisIdentity, InMemoryJournal
from tradeplat.paper.ledger import CASH, FEES, asset
from tradeplat.paper.order_events import OrderEvent, OrderEventType
from tradeplat.paper.order_replay import OrderProjection, replay_order_state
from tradeplat.strategies.canonical import sha256_hex


@dataclass
class _RFill:
    fill_id: str
    order_id: str
    symbol: str
    side: str
    qty: Decimal
    at: datetime


@dataclass
class Recovered:
    accounts: dict[str, Decimal] = field(default_factory=dict)
    ledger_ids: list[str] = field(default_factory=list)
    positions: dict[str, tuple[Decimal, Decimal]] = field(default_factory=dict)  # symbol -> (qty, cost from ledger)
    orders: dict[str, OrderProjection] = field(default_factory=dict)
    fill_ids: list[str] = field(default_factory=list)
    fees_from_fills: Decimal = Decimal(0)
    budgets: dict[str, Decimal] = field(default_factory=dict)
    lifecycles: tuple[str, ...] = ()
    peak: Decimal = Decimal(0)
    marks: dict[str, tuple[Decimal, datetime]] = field(default_factory=dict)  # symbol -> (price, bar close time)
    checkpoints: dict[tuple[str, str], datetime] = field(default_factory=dict)
    gap_ids: tuple[str, ...] = ()
    halted: bool = False
    integrity_failure: bool = False  # at least one accounting-integrity failure is not cleared
    integrity_ids: tuple[str, ...] = ()  # identities of the uncleared failures
    cleared_ids: tuple[str, ...] = ()  # identities of the failures an honored operator clearance examined
    halt_seq: int = 0  # journal sequence of the latest halt unit
    operator_actions: tuple[str, ...] = ()  # keys of the honored resume and clearance units
    submissions: tuple[str, ...] = ()
    problems: list[str] = field(default_factory=list)

    @property
    def cash(self) -> Decimal:
        return self.accounts.get(CASH, Decimal(0))


def state_fingerprint(seq: int, head_hash: str, accounts: dict[str, Decimal], qty: dict[str, Decimal], peak: Decimal,
                      halted: bool, integrity_ids: tuple[str, ...]) -> str:
    """What an operator authorization is bound to: the journal head and the money-relevant state at it."""
    return sha256_hex(["QUANT-STATE-v1", seq, head_hash,
                       [[a, canonical_text(v)] for a, v in sorted(accounts.items()) if v != 0],
                       [[sym, canonical_text(q)] for sym, q in sorted(qty.items()) if q != 0],
                       canonical_text(peak), halted, sorted(integrity_ids)])


def _t(s: str) -> datetime:
    return datetime.fromisoformat(s).astimezone(UTC)


def load_eligible(journal: InMemoryJournal, genesis: GenesisIdentity) -> list[str]:
    """Reasons the history cannot be loaded (empty = eligible). Never raises."""
    out = [f"chain:{code}@{seq}" for code, seq in journal.verify()]
    if journal.genesis != genesis.hash:
        out.append("genesis:identity_mismatch")
    if not journal.entries:
        return [*out, "history:empty"]
    first = journal.entries[0].unit
    if (first.unit_type, first.unit_key) != ("operator", "genesis"):
        out.append("genesis:first_unit")
    deposits = [e for en in journal.entries for e in en.unit.evidence
                if e.stream == "ledger_entry" and e.ident == "deposit:initial"]
    if len(deposits) != 1:
        out.append("genesis:deposit_count")
    elif first.evidence[0] is not deposits[0] and first.evidence[0] != deposits[0]:
        out.append("genesis:deposit_not_in_genesis_unit")
    else:
        rec = deposits[0].record
        cash = [ln for ln in rec[4] if ln[0] == CASH]
        meta = dict(tuple(p) for p in rec[5])
        if len(cash) != 1 or Decimal(cash[0][1]) != genesis.initial_cash:
            out.append("genesis:deposit_amount")
        if meta.get("policy_fingerprint") != genesis.policy_fingerprint:
            out.append("genesis:deposit_policy")
    return out


def reconstruct(journal: InMemoryJournal, genesis: GenesisIdentity, allowed: frozenset[str] | None = None) -> Recovered:
    """Rebuild the projection from evidence alone. Problems are collected, never raised; a problem means the
    projection must not be trusted. With `allowed` (the operator allow-list) an operator unit by anyone else is a
    problem and is not honored. A resume or clearance is honored only if it is bound to the head just before it and to
    the state fingerprint there; loading therefore never resumes anything on its own."""
    r = Recovered(peak=genesis.initial_cash)
    events: list[OrderEvent] = []
    fills: list[_RFill] = []
    qty: dict[str, Decimal] = {}
    life: list[str] = []
    gaps: list[str] = []
    subs: list[str] = []
    failures: set[str] = set()
    cleared: set[str] = set()
    honored: list[str] = []
    for en in journal.entries:
        if en.unit.unit_type == "halt":
            r.halted = True
            r.halt_seq = en.seq
        for ev in en.unit.evidence:
            if ev.stream in ("operator_resume", "integrity_clearance"):
                rec = ev.record
                live_ids = tuple(sorted(failures - cleared))
                want = state_fingerprint(en.seq - 1, en.prev_hash, r.accounts, qty, r.peak, r.halted, live_ids)
                why = None
                if allowed is not None and rec[2] not in allowed:
                    why = "unauthorized"
                elif rec[5] != en.seq - 1 or rec[6] != want:
                    why = "binding"
                elif ev.stream == "operator_resume" and (not r.halted or rec[7] != r.halt_seq or live_ids):
                    why = "resume_state"
                elif ev.stream == "integrity_clearance" and (not live_ids or tuple(rec[7]) != live_ids):
                    why = "clearance_state"
                if why is not None:
                    r.problems.append(f"operator:{why}:{ev.ident}")
                elif ev.stream == "operator_resume":
                    r.halted = False
                    honored.append(ev.ident)
                else:
                    cleared |= set(live_ids)
                    honored.append(ev.ident)
        for ev in en.unit.evidence:
            rec, st = ev.record, ev.stream
            try:
                if st == "ledger_entry":
                    r.ledger_ids.append(ev.ident)
                    for acct, dr, cr in rec[4]:
                        r.accounts[acct] = r.accounts.get(acct, Decimal(0)) + Decimal(dr) - Decimal(cr)
                elif st == "fill":
                    f = _RFill(rec[1], rec[2], rec[3], rec[4], Decimal(rec[5]), _t(rec[8]))
                    fills.append(f)
                    r.fill_ids.append(f.fill_id)
                    r.fees_from_fills += Decimal(rec[7])
                    qty[f.symbol] = qty.get(f.symbol, Decimal(0)) + (f.qty if f.side == Side.BUY else -f.qty)
                elif st == "fill_budget":
                    r.budgets[ev.ident] = Decimal(rec[2])
                elif st == "order_event":
                    events.append(OrderEvent(rec[3], OrderEventType(rec[4]), rec[5], _t(rec[6]),
                                             tuple((a, b) for a, b in rec[7])))
                elif st == "lifecycle":
                    life.append(ev.ident)
                elif st == "bar_gap":
                    gaps.append(ev.ident)
                elif st == "reporting_failure":
                    if rec[1] == "accounting_integrity":
                        failures.add(ev.ident)
                elif st == "submission":
                    subs.append(ev.ident)
                    if rec[8] is not None:
                        r.peak = Decimal(rec[8])
                elif st == "valuation":
                    r.peak = Decimal(rec[4])
                elif st == "bar":
                    sym, tf, opened = rec[3], rec[4], _t(rec[5])
                    close = opened + timedelta(milliseconds=Timeframe(tf).duration_ms)
                    r.marks[sym] = (Decimal(rec[6]), close)
                    if (prev := r.checkpoints.get((sym, tf))) is None or opened > prev:
                        r.checkpoints[(sym, tf)] = opened
            except (ValueError, KeyError, TypeError, IndexError, ArithmeticError):
                r.problems.append(f"evidence:unreadable:{st}")
    r.lifecycles, r.gap_ids, r.submissions = tuple(life), tuple(gaps), tuple(subs)
    r.integrity_ids = tuple(sorted(failures - cleared))
    r.integrity_failure = bool(r.integrity_ids)
    r.cleared_ids = tuple(sorted(cleared))
    r.operator_actions = tuple(honored)
    for sym, q in qty.items():
        r.positions[sym] = (q, r.accounts.get(asset(sym), Decimal(0)))
    if sum(r.accounts.values(), Decimal(0)) != 0:
        r.problems.append("ledger:unbalanced")
    if r.fees_from_fills != r.accounts.get(FEES, Decimal(0)):
        r.problems.append("fills:fee_total_mismatch")
    if any(q < 0 for q in qty.values()):
        r.problems.append("positions:negative")
    res = replay_order_state(events, fills)
    r.orders = {p.order_id: p for p in res.orders}
    # the order of the events is proven by the verified chain, so the replay's own caveat is the only one tolerated
    r.problems += [f"orders:{d.code}" for d in res.diagnostics if d.code != "ORDERING_UNPROVEN"]
    return r


def head_fingerprint(journal: InMemoryJournal, r: Recovered) -> tuple[int, str]:
    """(journal head sequence, fingerprint of the projected state at it): what an authorization must quote."""
    seq = len(journal.entries)
    head = journal.entries[-1].entry_hash if journal.entries else journal.genesis
    qty = {sym: q for sym, (q, _) in r.positions.items()}
    return seq, state_fingerprint(seq, head, r.accounts, qty, r.peak, r.halted, r.integrity_ids)


def state_verified(r: Recovered, live: Any) -> list[str]:
    """Differences between the projection and a live exchange (empty = verified). Includes the projection's own
    problems: an inconsistent projection can never verify anything."""
    out = list(r.problems)

    def chk(name: str, a: Any, b: Any) -> None:
        if a != b:
            out.append(f"mismatch:{name}")
    chk("cash", r.cash, live.cash)
    chk("peak", r.peak, live._peak)  # noqa: SLF001
    chk("halted", r.halted, live.halted)
    chk("integrity", r.integrity_failure, live.integrity_blocked)
    chk("ledger_ids", r.ledger_ids, [e.entry_id for e in live.ledger.entries])
    chk("fill_ids", r.fill_ids, [f.fill_id for f in live.fills])
    chk("budgets", r.budgets, dict(live._fill_budgets))  # noqa: SLF001
    chk("lifecycles", set(r.lifecycles), set(live._lifecycles))  # noqa: SLF001
    chk("gaps", list(r.gap_ids), [g.gap_id for g in live.bar_gaps])
    chk("submissions", set(r.submissions), set(live._submissions))  # noqa: SLF001
    chk("checkpoints", r.checkpoints, dict(live._checkpoint))  # noqa: SLF001
    chk("marks", {s: p for s, (p, _) in r.marks.items()}, dict(live._marks))  # noqa: SLF001
    chk("positions", {s: v for s, v in r.positions.items() if v[0] != 0},
        {s: (p.qty, p.cost) for s, p in live.positions.items() if p.qty != 0})
    chk("order_ids", set(r.orders), set(live.orders))
    for oid, o in live.orders.items():
        p = r.orders.get(oid)
        if p is not None and (p.status != o.status.value or p.filled_qty != o.filled_qty):
            out.append(f"mismatch:order:{oid}")
    return out


def may_resume_entries(r: Recovered, now: datetime, max_mark_age_s: int, *, load_problems: list[str],
                       state_problems: list[str]) -> list[str]:
    """Reasons new entries must NOT be allowed (empty = they may be). A halt or an integrity block always blocks: only
    an explicit operator act (J4) clears them. A missing or stale mark for a held symbol blocks entries only."""
    out = []
    if load_problems:
        out.append("not_load_eligible")
    if state_problems:
        out.append("not_state_verified")
    if r.halted:
        out.append("halted")
    if r.integrity_failure:
        out.append("integrity_blocked")
    for sym, (q, _) in sorted(r.positions.items()):
        if q > 0:
            if sym not in r.marks:
                out.append(f"missing_mark:{sym}")
            elif now - r.marks[sym][1] > timedelta(seconds=max_mark_age_s):
                out.append(f"stale_mark:{sym}")
    return out


def protective_exits_allowed(load_problems: list[str], state_problems: list[str]) -> bool:
    """Exits that only reduce risk stay available through a halt, stale marks and a missing mark; they need a sound
    history and a verified state, nothing more."""
    return not load_problems and not state_problems


def operator_allowlist(environ: Mapping[str, str]) -> frozenset[str]:
    """QUANT_OPERATOR_IDS (comma separated). Empty or missing authorizes nobody. This is authorization only: who the
    caller really is must be established by the API layer's authentication before an id is passed in."""
    return frozenset(x.strip() for x in environ.get("QUANT_OPERATOR_IDS", "").split(",") if x.strip())
