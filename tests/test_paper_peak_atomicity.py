"""The high-water mark moves only inside a committed submission (M5-G4-C-C-A). Before this fix portfolio_snapshot()
advanced the peak while submit_entry was still deciding, and _commit_submission's undo did not restore it: a failed
submission left an unexplained, permanent increase in a risk input (the drawdown limit)."""
# ruff: noqa: E501
from decimal import Decimal as D

import pytest

import tradeplat.paper.exchange as exm
from tests.conftest import NOW
from tests.test_paper_submission_contexts import exchange, market, prop
from tradeplat.paper.exchange import Pos
from tradeplat.paper.fills import OrderType

MARKS = {"ETHUSDT": D("3000")}  # cash 10000 + 1.5 x 3000 = equity 14500 > the peak 10000


def held(cfg):
    ex = exchange(cfg, loose=True)
    ex.positions["ETHUSDT"] = Pos(qty=D("1.5"), cost=D("3000"), entry_fees=D("3"), lifecycle_id="x2")
    return ex


def state(ex):
    return (repr(ex._peak), sorted(ex._submissions), sorted(ex.orders), sorted(ex._lifecycles), sorted(ex._seen_trades),
            sorted(ex._rules.items()), [repr(e) for e in ex.risk_events], sorted(ex._event_ids))


def submit(ex, **kw):
    return ex.submit_entry(prop(), market(**kw), kind=OrderType.LIMIT, now=NOW, marks=MARKS)


def test_a_committed_accepted_submission_advances_the_peak_and_records_the_transition(cfg):
    ex = held(cfg)
    decision, order = submit(ex)
    assert decision.approved and order is not None and ex._peak == D("14500")
    sub = ex._submissions["t-00000001"]
    assert (sub.peak_before, sub.peak_after, sub.equity_used) == (D("10000"), D("14500"), D("14500"))
    assert sub.marks_used == (("ETHUSDT", D("3000")),)


def test_a_normally_rejected_submission_still_commits_its_peak_transition(cfg):
    ex = held(cfg)
    decision, order = submit(ex, bid="99000.0", ask="100000.0")  # spread too wide: a recorded rejection
    assert not decision.approved and order is None and ex._peak == D("14500")
    sub = ex._submissions["t-00000001"]
    assert (sub.peak_before, sub.peak_after, sub.order_id) == (D("10000"), D("14500"), None) and sub.event_id


def test_a_retry_returns_the_original_outcome_and_never_touches_the_peak(cfg):
    ex = held(cfg)
    first = submit(ex)
    again = ex.submit_entry(prop(), market(), kind=OrderType.LIMIT, now=NOW, marks={"ETHUSDT": D("9999")})  # other marks
    assert again[0] == first[0] and ex._peak == D("14500")
    assert ex._submissions["t-00000001"].equity_used == D("14500")


@pytest.mark.parametrize("failure", [RuntimeError("injected"), KeyboardInterrupt()], ids=["exception", "base_exception"])
@pytest.mark.parametrize("where", ["evaluate", "model_copy"])
def test_a_failure_anywhere_after_the_valuation_leaves_the_peak_and_everything_else_untouched(cfg, monkeypatch, where, failure):
    ex = held(cfg)
    before = state(ex)

    def boom(*a, **k):
        raise failure
    if where == "evaluate":
        monkeypatch.setattr(exm, "evaluate", boom)
    elif where == "model_copy":
        monkeypatch.setattr(exm, "Submission", boom)  # the object is built from a copy of the decision
    with pytest.raises(type(failure)):
        submit(ex)
    assert state(ex) == before and ex._peak == D("10000")


@pytest.mark.parametrize("failure", [RuntimeError("injected"), KeyboardInterrupt()], ids=["exception", "base_exception"])
def test_a_failure_inside_the_commit_restores_the_peak(cfg, monkeypatch, failure):
    ex = held(cfg)
    before = state(ex)

    class Failing(dict):
        def __setitem__(self, k, v):
            raise failure  # the very last write of the commit
    ex._submissions = Failing(ex._submissions)
    with pytest.raises(type(failure)):
        submit(ex)
    assert state(ex) == before and ex._peak == D("10000")
    ex._submissions = dict(ex._submissions)
    decision, _ = submit(ex)  # and the retry works from the restored state
    assert decision.approved and ex._peak == D("14500")


def test_a_failure_inside_the_commit_of_a_rejection_restores_the_peak_as_well(cfg):
    ex = held(cfg)
    before = state(ex)

    class Failing(dict):
        def __setitem__(self, k, v):
            raise RuntimeError("injected")
    ex._submissions = Failing()
    with pytest.raises(RuntimeError):
        submit(ex, bid="99000.0", ask="100000.0")
    assert state(ex) == before


def test_the_public_snapshot_reports_the_would_be_peak_but_never_moves_it(cfg):
    ex = held(cfg)
    before = ex._peak
    snap = ex.portfolio_snapshot(MARKS, NOW)
    assert snap.peak_equity == D("14500") and ex._peak == before != D("14500")
    assert ex.record_valuation(MARKS, NOW, action_id="v1").peak_equity == D("14500") and ex._peak == D("14500")


def test_equity_used_is_recorded_separately_from_a_peak_that_did_not_move(cfg):
    ex = held(cfg)
    ex._peak = D("20000")  # an earlier, higher high-water mark: this submission's equity (14500) does not advance it
    decision, _ = submit(ex)
    sub = ex._submissions["t-00000001"]
    assert (sub.peak_before, sub.peak_after, sub.equity_used) == (D("20000"), D("20000"), D("14500")) and ex._peak == D("20000")
