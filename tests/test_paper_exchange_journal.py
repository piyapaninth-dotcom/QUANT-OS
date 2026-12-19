"""The exchange commits every operation as one journal unit (M5-G4-C-J2): evidence coverage, the journal as the commit
point (any refusal restores all in-memory state), retries, lost acknowledgements, conflicts and stale writers."""
# ruff: noqa: E501, SLF001
import hashlib
import json
from datetime import timedelta
from decimal import Decimal as D

import pytest

import tradeplat.paper.exchange as mod
from tests.conftest import NOW, proposal_dict
from tests.test_paper_halt_events import _numeric_boom
from tests.test_paper_numeric import POL, _bar, _market
from tradeplat.core.schemas import TradeProposal
from tradeplat.paper import journal_records as R
from tradeplat.paper.exchange import PaperExchange
from tradeplat.paper.fills import OrderType
from tradeplat.paper.journal import (
    GenesisIdentity,
    InMemoryJournal,
    JournalConflict,
    JournalError,
    JournalUnit,
    StaleWriter,
)
from tradeplat.paper.numeric import NumericError
from tradeplat.paper.order_events import OrderEvent
from tradeplat.paper.order_replay import replay_order_state

H = timedelta(hours=1)
E, SL, TP = "t-00000001:entry", "t-00000001:sl", "t-00000001:tp"
BAR0 = ("100500", "101000", "99900", "100800")


def fresh_journal(cfg):
    return InMemoryJournal(GenesisIdentity(cfg.sha256, POL.fingerprint, D(10_000), "PAPER", D("0.1")).hash)


def make(cfg):
    j = fresh_journal(cfg)
    return PaperExchange(cfg, D(10_000), NOW, POL, journal=j), j


def submit(ex, kind=OrderType.LIMIT, trade="t-00000001", **kw):
    return ex.submit_entry(TradeProposal(**proposal_dict(trade_id=trade)), _market("0.001", "0.1"), kind=kind, now=NOW, marks={}, **kw)


def evidence(j, stream):
    return [ev for en in j.entries for ev in en.unit.evidence if ev.stream == stream]


def types(j):
    return [en.unit.unit_type for en in j.entries]


def state(ex, j):
    return ({k: dict(vars(o)) for k, o in ex.orders.items()}, list(ex.order_events.events), list(ex.risk_events),
            list(ex.fills), [e.entry_id for e in ex.ledger.entries], dict(ex._fill_budgets), ex.halted, ex._peak,
            dict(ex._submissions), dict(ex._bars), dict(ex._checkpoint), dict(ex._marks), dict(ex._rules),
            list(ex.reporting_failures), len(j.entries), len(j.conflict_log))


# ---- coverage ---------------------------------------------------------------------------------------------------
def test_a_new_exchange_journals_its_deposit_and_refuses_a_foreign_or_used_journal(cfg):
    ex, j = make(cfg)
    assert types(j) == ["operator"] and [e.ident for e in evidence(j, "ledger_entry")] == ["deposit:initial"] and j.verify() == []
    with pytest.raises(ValueError):
        PaperExchange(cfg, D(10_000), NOW, POL, journal=j)  # the journal already has history
    with pytest.raises(ValueError):
        PaperExchange(cfg, D(20_000), NOW, POL, journal=fresh_journal(cfg))  # another genesis identity


def test_every_operation_is_one_unit_and_every_stream_is_covered(cfg):
    ex, j = make(cfg)
    submit(ex)
    ex.on_bar(_bar(0, *BAR0))
    ex.cancel(TP, action_id="c1", at=NOW + H, actor="ops")
    c = ex.close_position("BTCUSDT", NOW + 2 * H, action_id="m1", actor="ops")
    ex.on_bar(_bar(2, "100800", "101000", "100500", "100900"))
    ex.halt(now=NOW + 3 * H)
    assert types(j) == ["operator", "submission", "bar", "cancel", "manual_close", "bar", "halt"]
    assert j.verify() == [] and j.conflict_log == []
    # every live stream equals the journaled evidence, in order
    assert [e.record[1] for e in evidence(j, "order_event")] == [e.event_id for e in ex.order_events.events]
    assert [e.ident for e in evidence(j, "ledger_entry")] == [e.entry_id for e in ex.ledger.entries]
    assert [e.ident for e in evidence(j, "fill")] == [f.fill_id for f in ex.fills]
    assert [e.ident for e in evidence(j, "fill_budget")] == list(ex._fill_budgets)
    assert [e.ident for e in evidence(j, "risk_event")] == [e.event_id for e in ex.risk_events]
    assert [e.ident for e in evidence(j, "bar")] == list(ex._bars)
    assert [e.ident for e in evidence(j, "symbol_rule")] == ["t-00000001:rules"] and [e.ident for e in evidence(j, "lifecycle")] == [E]
    assert [e.record[2] for e in evidence(j, "action")] == ["cancel", "manual_close", "halt"] and c.order_id.startswith("close:")


def test_the_submission_record_carries_the_peak_transition_and_a_rejection_is_journaled(cfg):
    ex, j = make(cfg)
    submit(ex)
    [sub] = evidence(j, "submission")
    assert sub.record[3] is True and sub.record[4] == E and sub.record[7] == "10000" and sub.record[8] == "10000" and sub.record[11] == cfg.sha256
    d, o = ex.submit_entry(TradeProposal(**proposal_dict(trade_id="t-00000002", proposed_position_size="5")), _market("0.001", "0.1"), kind=OrderType.LIMIT, now=NOW, marks={})
    assert not d.approved and o is None
    assert types(j)[-1] == "submission" and evidence(j, "submission")[-1].record[3] is False and len(evidence(j, "risk_event")) == 1
    assert j.verify() == []


def test_the_unit_evidence_replays_to_the_live_order_state(cfg):
    ex, j = make(cfg)
    submit(ex)
    ex.on_bar(_bar(0, *BAR0))
    ex.close_position("BTCUSDT", NOW + 2 * H, action_id="m1", actor="ops")
    ex.on_bar(_bar(2, "100800", "101000", "100500", "100900"))
    events = [OrderEvent(r[3], mod.OrderEventType(r[4]), r[5], ex.order_events.events[i].at, tuple(tuple(p) for p in r[7]))
              for i, r in enumerate(e.record for e in evidence(j, "order_event"))]
    res = replay_order_state(events, ex.fills)
    assert [d.code for d in res.diagnostics] == ["ORDERING_UNPROVEN"] and res.consistent
    assert {p.order_id: p.status for p in res.orders} == {k: o.status.value for k, o in ex.orders.items()}


# ---- idempotence --------------------------------------------------------------------------------------------------
def test_retries_and_no_ops_write_no_unit(cfg):
    ex, j = make(cfg)
    submit(ex)
    ex.on_bar(_bar(0, *BAR0))
    n = len(j.entries)
    submit(ex)  # the same proposal again
    ex.on_bar(_bar(0, *BAR0))  # a committed bar again
    ex.cancel(E, action_id="c0", at=NOW + H, actor="ops")  # the entry is already filled: nothing to cancel
    assert len(j.entries) == n
    ex.halt(now=NOW + H)
    ex.halt(now=NOW + H)  # the identical halt again changes nothing
    ex.halt(now=NOW + 2 * H)  # already halted and nothing to cancel: not an event
    assert len(j.entries) == n + 1 and types(j)[-1] == "halt"


# ---- the journal is the commit point -----------------------------------------------------------------------------
OPS = {
    "submission": lambda ex: submit(ex),
    "bar": lambda ex: ex.on_bar(_bar(0, *BAR0)),
    "cancel": lambda ex: ex.cancel(E, action_id="c1", at=NOW + H, actor="ops"),
    "close": lambda ex: ex.close_position("BTCUSDT", NOW + 2 * H, action_id="m1", actor="ops"),
    "halt": lambda ex: ex.halt(now=NOW + 2 * H),
}


def prepared(cfg, op):
    ex, j = make(cfg)
    if op != "submission":
        submit(ex)
    if op in ("close",):
        ex.on_bar(_bar(0, *BAR0))
    return ex, j


@pytest.mark.parametrize("op", list(OPS))
def test_a_refused_commit_restores_every_piece_of_state_and_the_retry_works(cfg, op):
    ex, j = prepared(cfg, op)
    before = state(ex, j)

    def boom():
        raise RuntimeError("storage down")
    j.before_append = boom
    with pytest.raises(RuntimeError):
        OPS[op](ex)
    j.before_append = None
    assert state(ex, j) == before
    OPS[op](ex)
    assert len(j.entries) == before[-2] + 1 and j.verify() == []


@pytest.mark.parametrize("op", list(OPS))
def test_a_lost_acknowledgement_still_commits_the_operation_exactly_once(cfg, op):
    ex, j = prepared(cfg, op)
    ref, jr = prepared(cfg, op)  # the same operation without trouble
    n = len(j.entries)
    j.lose_next_ack = True
    OPS[op](ex)
    OPS[op](ref)
    assert len(j.entries) == n + 1 and [e.entry_hash for e in j.entries] == [e.entry_hash for e in jr.entries]


@pytest.mark.parametrize("op", list(OPS))
def test_a_stale_writer_changes_nothing(cfg, op):
    ex, j = prepared(cfg, op)
    j.take_over(j.epoch)  # another writer took over
    before = state(ex, j)[:-1]
    with pytest.raises(StaleWriter):
        OPS[op](ex)
    assert state(ex, j)[:-1] == before and j.conflict_log[-1].code == "STALE_WRITER"


def test_a_conflicting_unit_in_the_journal_refuses_the_operation_whole(cfg):
    ex, j = make(cfg)
    j.commit(JournalUnit("submission", "t-00000001", (R.fill_budget("other", D(1)),)), ex._epoch)  # the key is taken
    before = state(ex, j)[:-1]
    with pytest.raises(JournalConflict):
        submit(ex)
    assert state(ex, j)[:-1] == before and j.conflict_log[-1].code == "UNIT_KEY_CONFLICT" and "t-00000001" not in ex._submissions


def test_a_journal_that_cannot_record_a_refusal_fails_closed(cfg):
    ex, j = make(cfg)
    j.take_over(j.epoch)

    class Broken(list):
        def append(self, item):
            raise OSError("disk full")
    j.conflict_log = Broken()
    with pytest.raises(OSError):
        submit(ex)  # the stale writer's refusal could not be recorded
    assert j.failed_closed
    fresh = j.take_over(j.epoch)
    with pytest.raises(JournalError):
        j.commit(JournalUnit("bar", "x", (R.fill_budget("z", D(1)),)), fresh)  # even a valid writer is refused


def test_a_numeric_failure_halts_and_journals_the_halt_unit_after_the_rollback(cfg, monkeypatch):
    ex, j = make(cfg)
    submit(ex)
    monkeypatch.setattr(mod, "Fill", _numeric_boom)
    with pytest.raises(NumericError):
        ex.on_bar(_bar(0, *BAR0))
    assert ex.halted and types(j)[-1] == "halt" and types(j).count("bar") == 0
    assert j.entries[-1].unit.unit_key.startswith("numeric_halt:") and j.verify() == []
    kinds = [e.record[3] for e in evidence(j, "risk_event")]
    assert kinds == ["HALT_ENTRY_CANCELLED", "NUMERIC_HALT"]


def test_a_journal_failure_during_the_numeric_halt_keeps_the_halt_and_shows_the_failure(cfg, monkeypatch):
    ex, j = make(cfg)
    submit(ex)
    monkeypatch.setattr(mod, "Fill", _numeric_boom)
    j.before_append = lambda: (_ for _ in ()).throw(RuntimeError("down"))
    with pytest.raises(NumericError):  # the original error still propagates
        ex.on_bar(_bar(0, *BAR0))
    assert ex.halted and [(f.kind, f.message) for f in ex.reporting_failures] == [("diagnostic", "journal_failed:RuntimeError")]


def streams(j, i):
    return [e.stream for e in j.entries[i].unit.evidence]


def test_the_evidence_positions_inside_each_unit_are_fixed(cfg):
    ex, j = make(cfg)
    submit(ex)
    ex.on_bar(_bar(0, *BAR0))
    ex.cancel(TP, action_id="c1", at=NOW + H, actor="ops")
    ex.close_position("BTCUSDT", NOW + 2 * H, action_id="m1", actor="ops")
    ex.halt(now=NOW + 3 * H)
    assert streams(j, 0) == ["ledger_entry"]
    assert streams(j, 1) == ["order_event"] * 3 + ["symbol_rule", "lifecycle", "submission"]
    assert streams(j, 2) == ["fill", "ledger_entry", "fill_budget", "bar"]  # per fill: fill, ledger, budget; footer last
    assert streams(j, 3) == ["order_event", "action"]
    assert streams(j, 4) == ["order_event", "order_event", "action"] and j.entries[4].unit.evidence[0].record[4] == "ORDER_CANCELED"
    assert streams(j, 5) == ["action"]  # a halt with nothing to cancel still records the state change
    assert [e.record[0] for e in j.entries[1].unit.evidence[:3]] == ["order_event"] * 3
    assert [e.record[3] for e in j.entries[1].unit.evidence[:3]] == [E, SL, TP]


def test_a_halt_that_cancels_orders_the_risk_event_before_the_order_events(cfg):
    ex, j = make(cfg)
    submit(ex)
    ex.halt(now=NOW + H)
    s = streams(j, 2)
    assert s.index("risk_event") < s.index("order_event") and s[-1] == "action"


def test_every_fill_in_every_bar_unit_is_followed_by_its_own_ledger_entry_then_its_budget(cfg):
    ex, j = make(cfg)
    submit(ex)
    ex.on_bar(_bar(0, *BAR0))
    ex.close_position("BTCUSDT", NOW + 2 * H, action_id="m1", actor="ops")
    ex.on_bar(_bar(2, "100800", "101000", "100500", "100900"))
    seen = 0
    for en in j.entries:
        ev = en.unit.evidence
        for i, e in enumerate(ev):
            if e.stream == "fill":
                seen += 1
                assert ev[i + 1].stream == "ledger_entry" and ev[i + 1].ident == e.ident
                if ev[i + 2].stream == "fill_budget":  # only entry fills carry a budget
                    assert ev[i + 2].ident == e.ident
    assert seen == len(ex.fills) >= 2  # shortcut: one symbol cannot hold two same-bar entries under the risk rules


def test_genesis_is_the_operator_unit_keyed_genesis_at_sequence_one_with_a_pinned_hash(cfg):
    ex, j = make(cfg)
    en = j.entries[0]
    assert (en.seq, en.unit.unit_type, en.unit.unit_key, en.prev_hash) == (1, "operator", "genesis", j.genesis)
    assert [e.stream for e in en.unit.evidence] == ["ledger_entry"]
    assert en.unit.content_hash == "086d4672de03d67b1ab3c2de4e853fa40d0bb42b3cf97f6aaa0434a9bec064f9"
    # the entry hash depends on the genesis hash, which depends on the risk config file (line endings differ between
    # checkouts), so it is re-derived from literal bytes here instead of being pinned
    raw = json.dumps(["QUANT-JOURNAL-v1", 1, "operator", "genesis", j.genesis, en.unit.content_hash],
                     separators=(",", ":"), ensure_ascii=True)
    assert en.entry_hash == hashlib.sha256(raw.encode()).hexdigest()
