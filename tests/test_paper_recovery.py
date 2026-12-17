"""Journal-driven recovery verification (M5-G4-C-J3): clean recovery, corrupted evidence, marks, peak, pending
orders, partial fills, halt, rollback and the three separate predicates."""
# ruff: noqa: E501, SLF001
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal as D

import pytest

from tests.test_paper_exchange_journal import BAR0, NOW, E, H, TradeProposal, _bar, _market, make, proposal_dict, submit
from tradeplat.paper import journal_records as R
from tradeplat.paper.fills import OrderType
from tradeplat.paper.journal import InMemoryJournal, JournalConflict, JournalUnit
from tradeplat.paper.recovery import (
    load_eligible,
    may_resume_entries,
    protective_exits_allowed,
    reconstruct,
    state_verified,
)


def gen(ex):
    return ex.genesis_identity()


def check(ex, j):
    return load_eligible(j, gen(ex)), state_verified(reconstruct(j, gen(ex)), ex)


def life(cfg):
    ex, j = make(cfg)
    submit(ex)
    ex.on_bar(_bar(0, *BAR0))
    ex.close_position("BTCUSDT", NOW + 2 * H, action_id="m1", actor="ops")
    ex.on_bar(_bar(2, "100800", "101000", "100500", "100900"))
    return ex, j


def test_a_clean_history_recovers_and_equals_the_live_state_after_every_unit(cfg):
    ex, j = make(cfg)
    assert check(ex, j) == ([], [])
    submit(ex)
    assert check(ex, j) == ([], [])  # a pending order
    ex.on_bar(_bar(0, *BAR0))
    assert check(ex, j) == ([], [])  # filled, protective orders live
    ex.cancel("t-00000001:tp", action_id="c1", at=NOW + H, actor="ops")
    assert check(ex, j) == ([], [])
    ex.close_position("BTCUSDT", NOW + 2 * H, action_id="m1", actor="ops")
    ex.on_bar(_bar(2, "100800", "101000", "100500", "100900"))
    assert check(ex, j) == ([], [])
    ex.record_valuation({}, NOW + 3 * H, action_id="v1")
    ex.halt(now=NOW + 4 * H)
    assert check(ex, j) == ([], [])
    r = reconstruct(j, gen(ex))
    assert r.halted and r.peak == ex._peak and r.cash == ex.cash and r.checkpoints == ex._checkpoint


def test_a_partial_fill_is_recovered(cfg):
    ex, j = make(cfg)
    submit(ex, kind=OrderType.MARKET)
    ex.on_bar(_bar(0, *BAR0, v="0.05"))  # the bar can only take a sliver
    assert ex.orders[E].status.value == "PARTIALLY_FILLED"
    assert check(ex, j) == ([], [])
    assert reconstruct(j, gen(ex)).orders[E].status == "PARTIALLY_FILLED"


def test_the_peak_comes_back_only_from_submissions_and_valuations(cfg):
    ex, j = make(cfg)
    submit(ex)
    ex.on_bar(_bar(0, *BAR0))
    ex.portfolio_snapshot({"BTCUSDT": D("200000")}, NOW + H)  # read-only: leaves no trace
    assert reconstruct(j, gen(ex)).peak == ex._peak == D(10000)
    ex.record_valuation({"BTCUSDT": D("200000")}, NOW + H, action_id="v1")
    assert reconstruct(j, gen(ex)).peak == ex._peak > D(10000)
    assert check(ex, j) == ([], [])


def test_a_refused_valuation_leaves_peak_and_journal_alone_and_a_retry_is_idempotent(cfg):
    ex, j = make(cfg)
    submit(ex)
    ex.on_bar(_bar(0, *BAR0))
    n, peak = len(j.entries), ex._peak
    j.before_append = lambda: (_ for _ in ()).throw(RuntimeError("down"))
    with pytest.raises(RuntimeError):
        ex.record_valuation({"BTCUSDT": D("200000")}, NOW + H, action_id="v1")
    j.before_append = None
    assert ex._peak == peak and len(j.entries) == n
    ex.record_valuation({"BTCUSDT": D("200000")}, NOW + H, action_id="v1")
    high = ex._peak
    ex.record_valuation({"BTCUSDT": D("200000")}, NOW + H, action_id="v1")
    assert len(j.entries) == n + 1 and ex._peak == high


# ---- corruption ---------------------------------------------------------------------------------------------------
def tamper(j, i, fn):
    en = j.entries[i]
    ev = fn(list(en.unit.evidence))
    j.entries[i] = replace(en, unit=JournalUnit(en.unit.unit_type, en.unit.unit_key, tuple(ev)))


def test_corrupted_evidence_makes_the_history_not_loadable(cfg):
    ex, j = life(cfg)
    tamper(j, 2, lambda ev: [ev[0], *ev[2:]])  # a fill vanishes from its unit
    assert any(p.startswith("chain:") for p in load_eligible(j, gen(ex)))


def test_a_rewritten_chain_with_valid_hashes_is_caught_by_the_state_comparison(cfg):
    ex, j = life(cfg)
    n = len(j.entries[2].unit.evidence)
    forged = JournalUnit("bar", j.entries[2].unit.unit_key, j.entries[2].unit.evidence[: n - 1])  # drop the footer
    j.entries[2:] = []
    fresh = InMemoryJournal(j.genesis)
    w = fresh.take_over(0)
    for en in j.entries:
        fresh.commit(en.unit, w)
    fresh.commit(forged, w)
    assert load_eligible(fresh, gen(ex)) == []  # internally consistent ...
    assert state_verified(reconstruct(fresh, gen(ex)), ex)  # ... but it is not the live state


def test_a_foreign_genesis_or_wrong_deposit_is_not_loadable(cfg):
    ex, j = life(cfg)
    other = replace(gen(ex), initial_cash=D(20000))
    assert "genesis:identity_mismatch" in load_eligible(j, other)


def test_an_empty_history_is_not_loadable(cfg):
    ex, _ = make(cfg)
    assert "history:empty" in load_eligible(InMemoryJournal(gen(ex).hash), gen(ex))


def test_a_second_deposit_cannot_enter_and_a_missing_genesis_unit_is_not_loadable(cfg):
    ex, j = make(cfg)
    dup = R.Evidence("ledger_entry", "deposit:initial", j.entries[0].unit.evidence[0].record + ("x",))
    with pytest.raises(JournalConflict):
        j.commit(JournalUnit("operator", "again", (dup,)), ex._epoch)
    ex2, j2 = make(cfg)
    del j2.entries[0]
    assert load_eligible(j2, gen(ex2))


def test_any_unreadable_evidence_is_a_problem_not_a_crash(cfg):
    ex, j = life(cfg)
    en = j.entries[1]
    bad = R.Evidence("fill", "x", ("fill", "x", "o", "BTCUSDT", "BUY", "not-a-number", "1", "0", "2026-12-06T12:00:00+00:00"))
    j.entries[1] = replace(en, unit=JournalUnit(en.unit.unit_type, en.unit.unit_key, (*en.unit.evidence, bad)))
    assert "evidence:unreadable:fill" in reconstruct(j, gen(ex)).problems


def test_a_live_state_that_drifted_from_the_journal_is_reported(cfg):
    ex, j = life(cfg)
    ex._peak += 1
    ex.positions["BTCUSDT"].qty = D(7)
    ex.halted = True
    got = state_verified(reconstruct(j, gen(ex)), ex)
    assert {"mismatch:peak", "mismatch:positions", "mismatch:halted"} <= set(got)


# ---- the three predicates --------------------------------------------------------------------------------------------
def held(cfg):
    ex, j = make(cfg)
    submit(ex)
    ex.on_bar(_bar(0, *BAR0))
    return ex, j


def test_missing_or_stale_marks_block_entries_but_not_protective_exits(cfg):
    ex, j = held(cfg)
    r = reconstruct(j, gen(ex))
    close = r.marks["BTCUSDT"][1]
    ok = dict(load_problems=[], state_problems=[])
    assert may_resume_entries(r, close + timedelta(seconds=60), 60, **ok) == []
    assert may_resume_entries(r, close + timedelta(seconds=61), 60, **ok) == ["stale_mark:BTCUSDT"]
    r.marks.clear()
    assert may_resume_entries(r, close, 60, **ok) == ["missing_mark:BTCUSDT"]
    assert protective_exits_allowed([], []) and not protective_exits_allowed(["x"], []) and not protective_exits_allowed([], ["y"])


def test_a_halt_is_restored_exactly_and_never_resumed_by_recovery(cfg):
    ex, j = held(cfg)
    ex.halt(now=NOW + H)
    r = reconstruct(j, gen(ex))
    assert r.halted and state_verified(r, ex) == []
    assert "halted" in may_resume_entries(r, r.marks["BTCUSDT"][1], 60, load_problems=[], state_problems=[])


def test_an_integrity_failure_blocks_entries_and_is_restored(cfg):
    ex, j = held(cfg)
    ex._note_diagnostic("k", "s", "x")
    ex.reporting_failures[-1] = replace(ex.reporting_failures[-1], kind="accounting_integrity")
    j.commit(JournalUnit("operator", "i1", (R.reporting_failure("accounting_integrity", "s", "k", "x"),)), ex._epoch)
    r = reconstruct(j, gen(ex))
    assert r.integrity_failure and "integrity_blocked" in may_resume_entries(r, r.marks["BTCUSDT"][1], 60, load_problems=[], state_problems=[])


def test_problems_in_either_check_block_entries(cfg):
    ex, j = held(cfg)
    r = reconstruct(j, gen(ex))
    t = r.marks["BTCUSDT"][1]
    assert may_resume_entries(r, t, 60, load_problems=["a"], state_problems=["b"]) == ["not_load_eligible", "not_state_verified"]


def test_a_rolled_back_operation_leaves_nothing_to_recover(cfg):
    ex, j = held(cfg)
    j.before_append = lambda: (_ for _ in ()).throw(RuntimeError("down"))
    with pytest.raises(RuntimeError):
        ex.on_bar(_bar(2, "100800", "101000", "100500", "100900"))
    j.before_append = None
    assert check(ex, j) == ([], [])


# ---- a consistent but wrong history: valid hashes, edited evidence ---------------------------------------------------
import copy  # noqa: E402


def rewrite(j, fn):
    """A fresh, internally valid journal holding fn(index, evidence list) of every unit: the chain cannot catch this."""
    fresh = InMemoryJournal(j.genesis)
    w = fresh.take_over(0)
    for i, en in enumerate(j.entries):
        fresh.commit(JournalUnit(en.unit.unit_type, en.unit.unit_key, tuple(fn(i, list(en.unit.evidence)))), w)
    return fresh


def edit(stream, fn, nth=0):
    """fn(record list) -> record, applied to the nth evidence of that stream."""
    seen = [0]

    def go(_i, ev):
        out = []
        for e in ev:
            if e.stream == stream:
                if seen[0] == nth:
                    e = R.Evidence(e.stream, e.ident, tuple(fn(list(e.record))))
                seen[0] += 1
            out.append(e)
        return out
    return go


def test_genesis_must_be_the_operator_unit_with_the_one_deposit_of_the_right_amount_and_policy(cfg):
    ex, j = life(cfg)
    g = gen(ex)

    def relabel(j0, key):
        f = InMemoryJournal(j0.genesis)
        w = f.take_over(0)
        for i, en in enumerate(j0.entries):
            f.commit(JournalUnit(en.unit.unit_type, key if i == 0 else en.unit.unit_key, en.unit.evidence), w)
        return f
    assert "genesis:first_unit" in load_eligible(relabel(j, "other"), g)
    noid = rewrite(j, lambda i, ev: [R.Evidence("ledger_entry", "deposit:other", ("ledger_entry", "deposit:other", *ev[0].record[2:]))] + ev[1:] if i == 0 else ev)
    assert "genesis:deposit_count" in load_eligible(noid, g)

    def amount(rec):
        rec[4] = [[a, "5000" if a == "CASH" else d, c] for a, d, c in rec[4]]
        return tuple(rec)
    assert "genesis:deposit_amount" in load_eligible(rewrite(j, lambda i, ev: edit("ledger_entry", amount)(i, ev) if i == 0 else ev), g)

    def policy(rec):
        rec[5] = [[k, "x" if k == "policy_fingerprint" else v] for k, v in rec[5]]
        return tuple(rec)
    assert "genesis:deposit_policy" in load_eligible(rewrite(j, lambda i, ev: edit("ledger_entry", policy)(i, ev) if i == 0 else ev), g)
    assert load_eligible(rewrite(j, lambda i, ev: ev), g) == []  # the identity rewrite is clean


def test_the_peak_can_rise_through_a_submission_alone(cfg):
    ex, j = held(cfg)
    ex.submit_entry(TradeProposal(**proposal_dict(trade_id="t-00000009")), _market("0.001", "0.1"), kind=OrderType.LIMIT, now=NOW + H, marks={"BTCUSDT": D("200000")})
    assert ex._peak > D(10000) and "valuation" not in {e.unit.unit_type for e in j.entries}
    assert reconstruct(j, gen(ex)).peak == ex._peak


def test_edited_ledger_and_fill_evidence_is_reported_even_with_valid_hashes(cfg):
    ex, j = life(cfg)
    g = gen(ex)

    def unbalance(rec):
        rec[4] = [[a, d, str(D(c) + 1) if a == "CASH" and D(c) else c] for a, d, c in rec[4]]
        return tuple(rec)
    bad = rewrite(j, edit("ledger_entry", unbalance, 1))
    assert "ledger:unbalanced" in reconstruct(bad, g).problems

    def fee(rec):
        rec[7] = str(D(rec[7]) + 1)
        return tuple(rec)
    assert "fills:fee_total_mismatch" in reconstruct(rewrite(j, edit("fill", fee)), g).problems

    def oversell(rec):
        rec[5] = str(D(rec[5]) * 5)
        return tuple(rec)
    assert "positions:negative" in reconstruct(rewrite(j, edit("fill", oversell, 1)), g).problems

    def shift(rec):  # move value between cash and the asset: balanced, fees untouched, but the cash is wrong
        rec[4] = [[a, str(D(d) + 1) if a.startswith("ASSET") and D(d) else d, str(D(c) + 1) if a == "CASH" and D(c) else c]
                  for a, d, c in rec[4]]
        return tuple(rec)
    shifted = reconstruct(rewrite(j, edit("ledger_entry", shift, 1)), g)
    assert "ledger:unbalanced" not in shifted.problems and "mismatch:cash" in state_verified(shifted, ex)

    def ghost(rec):
        rec[2] = "ghost"
        return tuple(rec)
    assert any(p.startswith("orders:") for p in reconstruct(rewrite(j, edit("fill", ghost)), g).problems)


def test_each_projection_difference_is_named(cfg):
    ex, j = life(cfg)
    r = reconstruct(j, gen(ex))
    live = copy.copy(ex)
    live.ledger = copy.copy(ex.ledger)
    live.ledger.entries = ex.ledger.entries[:-1]
    assert "mismatch:ledger_ids" in state_verified(r, live)
    live = copy.copy(ex)
    live._fill_budgets = {}
    assert "mismatch:budgets" in state_verified(r, live)
    oid = next(iter(ex.orders))
    ex.orders[oid].filled_qty += 1
    assert f"mismatch:order:{oid}" in state_verified(r, ex)
    ex.orders[oid].filled_qty -= 1
    assert state_verified(r, ex) == []
