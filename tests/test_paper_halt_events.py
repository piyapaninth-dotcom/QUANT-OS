"""HALT_ENTRY_CANCELLED and NUMERIC_HALT (M5-B1-RISK-G1-D-B): direct halt, bar-time cancellation, integrity block and
numeric failure each have their own transaction boundary."""
from datetime import datetime
from decimal import Decimal as D

import pytest

import tradeplat.paper.exchange as mod
from tests.conftest import NOW, proposal_dict
from tests.test_paper_numeric import POL, _bar, _market, _setup
from tests.test_paper_regression import ENTRY_BAR, STOP_GAP, _FailingMarks
from tradeplat.core.schemas import MarketSnapshot, SymbolRules, TradeProposal
from tradeplat.paper.events import ContractError, EventType
from tradeplat.paper.exchange import PaperExchange, ReportingFailure
from tradeplat.paper.fills import Bar, OrderType
from tradeplat.paper.numeric import NumericError

HALT, NUM = EventType.HALT_ENTRY_CANCELLED, EventType.NUMERIC_HALT
LATER = NOW.replace(hour=NOW.hour + 3)
HOUR = _bar(1, "1", "1", "1", "1").open_time - _bar(0, "1", "1", "1", "1").open_time


def _kinds(ex):
    return [e.kind for e in ex.risk_events]


def _ev(e):
    return dict(e.evidence)


def _snap(ex):
    return ({k: dict(vars(o)) for k, o in ex.orders.items()}, list(ex.risk_events), dict(ex._event_ids),
            list(ex.reporting_failures), ex.halted)


def _eth(ex, trade_id="t-00000002"):
    mkt = MarketSnapshot(symbol="ETHUSDT", bid=D("2999.9"), ask=D("3000.0"), quote_volume_24h=D("1e10"),
                         rules=SymbolRules(tick_size=D("0.1"), step_size=D("0.001"), min_qty=D("0.001"),
                                           max_qty=D(1000), min_notional=D(10)))
    return ex.submit_entry(TradeProposal(**proposal_dict(trade_id=trade_id, symbol="ETHUSDT", proposed_entry="3000",
                                                         proposed_stop_loss="2970", proposed_take_profit="3090",
                                                         proposed_position_size="0.3")),
                           mkt, kind=OrderType.LIMIT, now=NOW, marks={})[1]


# ---- direct halt ---------------------------------------------------------------------------------------------------
def test_direct_halt_before_the_first_fill(cfg):
    ex, order = _setup(cfg)
    ex.halt(now=LATER)
    [e] = ex.risk_events
    assert e.kind is HALT and e.trade_id == order.order_id and e.at == LATER and e.stage == "halt"
    assert e.bar_key is None and _ev(e) == {"filled_qty": "0", "reason": "direct_halt", "symbol": "BTCUSDT"}
    assert ex.halted and order.status.value == "CANCELED"
    assert all(o.status.value == "CANCELED" for o in ex.orders.values())  # nothing to protect yet


def test_direct_halt_after_a_partial_entry_keeps_the_protective_exits(cfg):
    ex = PaperExchange(cfg, D(10_000), NOW, POL)
    _, order = ex.submit_entry(TradeProposal(**proposal_dict(proposed_position_size="0.010")),
                               _market("0.001", "0.1"), kind=OrderType.MARKET, now=NOW, marks={})
    ex.on_bar(_bar(0, "100000", "100500", "99500", "100200", v="0.04"))  # buys 0.004 only
    ex.halt(now=LATER)
    [e] = ex.risk_events
    assert e.trade_id == order.order_id and _ev(e)["filled_qty"] == "0.004"
    exits = [o for o in ex.orders.values() if o.parent_id == order.order_id]
    assert exits and all(o.status.value == "OPEN" and o.qty == D("0.004") for o in exits)  # resized, alive
    ex.on_bar(_bar(1, "90000", "90500", "88000", "89000"))  # the stop still fills while halted
    assert ex.positions["BTCUSDT"].qty == 0 and ex.reconcile() == []


def test_a_repeated_halt_adds_nothing_and_a_new_entry_after_resume_gets_its_own_event(cfg):
    ex, first = _setup(cfg)
    ex.halt(now=NOW)
    ex.halt(now=LATER)
    assert len(ex.risk_events) == 1
    ex.resume()
    _, second = ex.submit_entry(TradeProposal(**proposal_dict(trade_id="t-00000002")), _market("0.001", "0.1"),
                                kind=OrderType.LIMIT, now=NOW, marks={})
    ex.halt(now=LATER)
    assert [e.trade_id for e in ex.risk_events] == [first.order_id, second.order_id]


def test_halt_needs_a_timezone_aware_time_and_changes_nothing_otherwise(cfg):
    ex, _ = _setup(cfg)
    before = _snap(ex)
    with pytest.raises(TypeError):
        ex.halt()  # type: ignore[call-arg]
    with pytest.raises(ValueError, match="timezone"):
        ex.halt(now=datetime(2026, 1, 1))
    assert _snap(ex) == before
    empty = PaperExchange(cfg, D(10_000), NOW, POL)  # nothing pending: the time is still validated, not only used
    with pytest.raises(ValueError, match="timezone"):
        empty.halt(now=datetime(2026, 1, 1))
    assert not empty.halted


def test_an_event_is_recorded_only_for_a_cancellation_that_really_happened(cfg, monkeypatch):
    ex, order = _setup(cfg)
    monkeypatch.setattr(ex, "cancel", lambda oid, *a, **k: None)  # a cancellation that silently does nothing
    ex.halt(now=NOW)
    assert ex.risk_events == [] and order.status.value == "OPEN" and ex.halted  # no event claimed, entries blocked


def test_direct_halt_is_all_or_nothing_on_an_event_conflict(cfg):
    ex, order = _setup(cfg)
    clash = ex._halt_event(order, NOW, "halt", None, "direct_halt")
    ex._event_ids[clash.event_id] = "another-fingerprint"  # same event id already recorded with other content
    before = _snap(ex)
    with pytest.raises(ContractError):
        ex.halt(now=NOW)
    assert _snap(ex) == before and not ex.halted and order.status.value == "OPEN"


def test_direct_halt_restores_everything_when_a_later_cancellation_fails(cfg, monkeypatch):
    ex, first = _setup(cfg)
    second = _eth(ex)
    before = _snap(ex)
    real = ex.cancel

    def cancel(order_id, *a, **k):
        if order_id == second.order_id:
            raise RuntimeError("injected")
        real(order_id, *a, **k)
    monkeypatch.setattr(ex, "cancel", cancel)
    with pytest.raises(RuntimeError):
        ex.halt(now=NOW)
    assert _snap(ex) == before and not ex.halted and first.status.value == "OPEN"  # the first one came back too


def test_halt_cannot_clear_an_integrity_block(cfg):
    ex, order = _setup(cfg)
    ex.reporting_failures.append(ReportingFailure("accounting_integrity", order.order_id, "k", "no_ledger_entry"))
    ex.halt(now=NOW)
    assert ex.integrity_blocked and len(ex.reporting_failures) == 1


# ---- no event for ordinary cancellations -----------------------------------------------------------------------------
def test_ordinary_cancellations_make_no_halt_event(cfg):
    ex, order = _setup(cfg)
    ex.cancel(order.order_id, action_id="a", at=NOW, actor="test")
    assert ex.risk_events == []
    ex2, _ = _setup(cfg)
    ex2.on_bar(_bar(0, *ENTRY_BAR))
    ex2.close_position("BTCUSDT", NOW + 2 * HOUR, action_id=str(NOW + 2 * HOUR), actor="t")
    ex2.on_bar(_bar(1, "100800", "101000", "100000", "100800", v="50"))
    assert HALT not in _kinds(ex2) and NUM not in _kinds(ex2)
    ex3, o3 = _setup(cfg)
    o3.kind, o3.price = OrderType.MARKET, None
    ex3.on_bar(_bar(0, "108000", "109000", "107000", "108500"))  # refused at the fill
    assert _kinds(ex3) == [EventType.ENTRY_REFUSED_AT_FILL]


# ---- bar-start cancellation ------------------------------------------------------------------------------------------
def _blocked_with_pending(cfg):
    ex, order = _setup(cfg)
    ex.reporting_failures.append(ReportingFailure("accounting_integrity", order.order_id, "k", "no_ledger_entry"))
    return ex, order


def test_bar_start_cancellation_rolls_back_with_its_bar_and_is_recorded_once_on_retry(cfg, monkeypatch):
    ex, order = _blocked_with_pending(cfg)
    before = _snap(ex)
    marks = ex._marks
    monkeypatch.setattr(ex, "_marks", _FailingMarks(ex._marks))  # the bar fails at its very end
    bar = _bar(0, *ENTRY_BAR)
    with pytest.raises(RuntimeError):
        ex.on_bar(bar)
    monkeypatch.setattr(ex, "_marks", marks)
    assert _snap(ex) == before and order.status.value == "OPEN" and ex._event_ids == {}  # no stale ids
    monkeypatch.undo()
    ex.on_bar(bar)
    [e] = ex.risk_events
    assert e.kind is HALT and e.stage == "execution" and e.bar_key == bar.key and e.at == bar.close_time
    assert _ev(e)["reason"] == "entries_blocked_at_bar_start" and not ex.fills
    ex.on_bar(bar)
    assert len(ex.risk_events) == 1  # replay adds nothing


# ---- integrity-driven cancellation -----------------------------------------------------------------------------------
def _integrity_stop(ex):
    """BTC entry filled, its ledger entry lost, then the stop: the report fails with an integrity error."""
    ex.on_bar(_bar(0, *ENTRY_BAR))
    del ex.ledger._by_id[ex.fills[0].fill_id]
    ex.on_bar(_bar(1, *STOP_GAP))


def test_integrity_cancellation_records_events_and_keeps_the_exit(cfg):
    ex, _ = _setup(cfg)
    pending = _eth(ex)
    _integrity_stop(ex)
    assert ex.positions["BTCUSDT"].qty == 0 and ex.integrity_blocked and pending.status.value == "CANCELED"
    [e] = [x for x in ex.risk_events if x.kind is HALT]
    assert e.trade_id == pending.order_id and _ev(e)["reason"] == "integrity_block" and _ev(e)["symbol"] == "ETHUSDT"


def test_an_event_conflict_during_integrity_cancellation_keeps_exit_block_and_cancellation(cfg, monkeypatch):
    ex, _ = _setup(cfg)
    pending = _eth(ex)
    real = mod.record

    def record(events, index, event):
        if event.kind is HALT:
            raise ContractError("injected")
        return real(events, index, event)
    ex.on_bar(_bar(0, *ENTRY_BAR))
    del ex.ledger._by_id[ex.fills[0].fill_id]
    monkeypatch.setattr(mod, "record", record)
    ex.on_bar(_bar(1, *STOP_GAP))
    assert ex.positions["BTCUSDT"].qty == 0 and ex.integrity_blocked and pending.status.value == "CANCELED"
    assert HALT not in _kinds(ex)  # no event is claimed that was not recorded
    assert [(f.kind, f.subject_id, f.message) for f in ex.reporting_failures if f.kind == "diagnostic"] == [
        ("diagnostic", pending.order_id, "event_failed:ContractError")]


def test_a_cancellation_failure_during_integrity_handling_keeps_the_exit_and_still_blocks_the_entry(cfg, monkeypatch):
    ex, _ = _setup(cfg)
    stuck = _eth(ex)
    real = ex.cancel

    def cancel(order_id, *a, **k):
        if order_id == stuck.order_id:
            raise RuntimeError("secret /path")
        real(order_id, *a, **k)
    ex.on_bar(_bar(0, *ENTRY_BAR))
    del ex.ledger._by_id[ex.fills[0].fill_id]
    monkeypatch.setattr(ex, "cancel", cancel)
    ex.on_bar(_bar(1, *STOP_GAP))
    assert ex.positions["BTCUSDT"].qty == 0 and ex.integrity_blocked  # the protective exit stands
    assert stuck.status.value == "OPEN" and HALT not in _kinds(ex)  # not claimed as cancelled
    assert ("diagnostic", stuck.order_id, "cancel_failed:RuntimeError") in [(f.kind, f.subject_id, f.message)
                                                             for f in ex.reporting_failures]
    t = NOW + 5 * HOUR
    ex.on_bar(Bar("ETHUSDT", "1h", t, t + HOUR, D(3000), D(3010), D(2990), D(3000), D(100), True))  # entry fills here
    assert not [f for f in ex.fills if f.symbol == "ETHUSDT"]  # still cannot fill: entries are blocked


# ---- numeric failure -------------------------------------------------------------------------------------------------
def _numeric_boom(*a, **k):
    raise NumericError("injected 123.45 /secret")


@pytest.mark.parametrize("where", ["after_ledger_post", "after_budget"])
def test_a_numeric_failure_rolls_back_then_records_the_halt_events_and_reraises(cfg, monkeypatch, where):
    ex, order = _setup(cfg)
    if where == "after_ledger_post":
        monkeypatch.setattr(mod, "Fill", _numeric_boom)
    else:
        monkeypatch.setattr(ex, "_note_budget", _numeric_boom)
    bar = _bar(0, *ENTRY_BAR)
    with pytest.raises(NumericError, match="injected"):  # the original error, unchanged
        ex.on_bar(bar)
    assert not ex.fills and ex.ledger.is_balanced() and len(ex.ledger.entries) == 1 and ex._fill_budgets == {}
    assert ex.halted and order.status.value == "CANCELED" and ex.reporting_failures == []
    cancelled, numeric = ex.risk_events
    assert cancelled.kind is HALT and cancelled.trade_id == order.order_id
    assert _ev(cancelled)["reason"] == "numeric_halt"
    assert numeric.kind is NUM and numeric.trade_id == bar.key and numeric.at == bar.close_time
    assert numeric.evidence == (("error", "NumericError"), ("symbol", "BTCUSDT"))  # no amounts, fill ids or text
    assert "secret" not in repr(numeric) and "123.45" not in repr(numeric)
    assert ex.reconcile() == []


def test_a_cancellation_failure_after_a_numeric_failure_does_not_replace_it(cfg, monkeypatch):
    ex, order = _setup(cfg)
    monkeypatch.setattr(mod, "Fill", _numeric_boom)
    monkeypatch.setattr(ex, "cancel", lambda oid, *a, **k: (_ for _ in ()).throw(RuntimeError("secret /x")))
    with pytest.raises(NumericError):
        ex.on_bar(_bar(0, *ENTRY_BAR))
    assert ex.halted and order.status.value == "OPEN"  # not claimed as cancelled; entries stay blocked
    assert _kinds(ex) == [NUM]
    assert [(f.kind, f.message) for f in ex.reporting_failures] == [("diagnostic", "cancel_failed:RuntimeError")]
    assert not ex.integrity_blocked


def test_an_event_recording_failure_after_a_numeric_failure_does_not_replace_it(cfg, monkeypatch):
    ex, order = _setup(cfg)
    monkeypatch.setattr(mod, "Fill", _numeric_boom)
    monkeypatch.setattr(mod, "record", lambda *a, **k: (_ for _ in ()).throw(ContractError("secret /x")))
    with pytest.raises(NumericError):
        ex.on_bar(_bar(0, *ENTRY_BAR))
    assert ex.halted and order.status.value == "CANCELED" and ex.risk_events == []
    assert {(f.kind, f.message) for f in ex.reporting_failures} == {("diagnostic", "event_failed:ContractError")}
    assert all("secret" not in f.message for f in ex.reporting_failures)


def test_a_repeated_numeric_failure_of_the_same_bar_keeps_one_event(cfg, monkeypatch):
    ex, _ = _setup(cfg)
    ex.on_bar(_bar(0, *ENTRY_BAR))
    monkeypatch.setattr(mod, "Fill", _numeric_boom)  # the stop can never be applied
    bar = _bar(1, *STOP_GAP)
    for _ in range(2):
        with pytest.raises(NumericError):
            ex.on_bar(bar)
    assert _kinds(ex) == [NUM] and ex.reporting_failures == []  # same id, same content: a no-op the second time
    assert ex.positions["BTCUSDT"].qty > 0  # the position stays; nothing half applied


def test_a_halt_or_numeric_event_is_removed_with_a_later_failing_bar_only(cfg, monkeypatch):
    ex, _ = _setup(cfg)
    monkeypatch.setattr(mod, "Fill", _numeric_boom)
    with pytest.raises(NumericError):
        ex.on_bar(_bar(0, *ENTRY_BAR))
    kept = list(ex.risk_events)
    monkeypatch.undo()
    monkeypatch.setattr(ex, "_marks", _FailingMarks(ex._marks))
    with pytest.raises(RuntimeError):
        ex.on_bar(_bar(1, "100000", "100500", "99500", "100200"))
    assert ex.risk_events == kept and len(ex._event_ids) == len(kept)  # earlier events survive a later rollback


# ---- B1: a stuck cancellation at bar start ---------------------------------------------------------------------------
def _stuck_remainder(cfg, monkeypatch):
    """Partial entry (0.004 of 0.010), stop armed, entries blocked, and the BUY remainder impossible to cancel."""
    ex = PaperExchange(cfg, D(10_000), NOW, POL)
    _, entry = ex.submit_entry(TradeProposal(**proposal_dict(proposed_position_size="0.010")),
                               _market("0.001", "0.1"), kind=OrderType.MARKET, now=NOW, marks={})
    ex.on_bar(_bar(0, "100000", "100500", "99500", "100200", v="0.04"))
    assert ex.positions["BTCUSDT"].qty == D("0.004") and entry.status.value == "PARTIALLY_FILLED"
    ex.halted = True  # entries blocked (halt() itself would refuse to leave a half-done cancellation)
    real = ex.cancel
    monkeypatch.setattr(ex, "cancel", lambda oid, *a, **k: (_ for _ in ()).throw(RuntimeError("secret"))
                        if oid == entry.order_id else real(oid, *a, **k))
    return ex, entry


@pytest.mark.parametrize("volume", ["5", "0.02"])  # the stop closes the position / only reduces it (10% of the bar)
def test_a_stop_still_fills_when_the_buy_remainder_cannot_be_cancelled(cfg, monkeypatch, volume):
    ex, entry = _stuck_remainder(cfg, monkeypatch)
    buys = [f for f in ex.fills if f.side.value == "BUY"]
    ex.on_bar(_bar(1, "90000", "90500", "88000", "89000", v=volume))  # gaps through the 99000 stop
    sells = [f for f in ex.fills if f.side.value == "SELL"]
    assert [f for f in ex.fills if f.side.value == "BUY"] == buys  # the remainder never buys
    assert len(sells) == 1 and ex.positions["BTCUSDT"].qty < D("0.004")  # the stop was not reversed
    assert HALT not in _kinds(ex)  # no event claims a cancellation that did not happen
    assert [(f.kind, f.subject_id, f.message) for f in ex.reporting_failures] == [
        ("diagnostic", entry.order_id, "cancel_failed:RuntimeError")]
    assert any("reporting: diagnostic" in p for p in ex.reconcile())  # visible in reconciliation
    assert not ex.integrity_blocked


def test_a_stuck_cancellation_is_noted_once_however_many_bars_pass(cfg, monkeypatch):
    ex, entry = _stuck_remainder(cfg, monkeypatch)
    for i in range(1, 6):
        ex.on_bar(_bar(i, "100000", "100500", "99500", "100000", v="0.04"))
    assert [f.bar_key for f in ex.reporting_failures] == [_bar(1, "1", "1", "1", "1").key]  # the first bar stays
    assert len(ex.reporting_failures) == 1 and entry.status.value == "PARTIALLY_FILLED"


def test_different_orders_operations_and_error_classes_are_different_problems(cfg):
    ex, _ = _setup(cfg)
    ex._note_diagnostic("o1", "b1", "cancel_failed:RuntimeError")
    ex._note_diagnostic("o1", "b2", "cancel_failed:RuntimeError")  # same problem again
    ex._note_diagnostic("o2", "b2", "cancel_failed:RuntimeError")  # another order
    ex._note_diagnostic("o1", "b2", "cancel_failed:ValueError")  # another error class
    ex._note_diagnostic("o1", "b2", "event_failed:RuntimeError")  # another operation
    assert [(f.subject_id, f.message, f.bar_key) for f in ex.reporting_failures] == [
        ("o1", "cancel_failed:RuntimeError", "b1"), ("o2", "cancel_failed:RuntimeError", "b2"),
        ("o1", "cancel_failed:ValueError", "b2"), ("o1", "event_failed:RuntimeError", "b2")]


def test_a_rolled_back_diagnostic_is_noted_again_when_the_bar_is_retried(cfg, monkeypatch):
    ex, entry = _stuck_remainder(cfg, monkeypatch)
    marks = ex._marks
    monkeypatch.setattr(ex, "_marks", _FailingMarks(ex._marks))
    bar = _bar(1, "100000", "100500", "99500", "100000", v="0.04")
    with pytest.raises(RuntimeError, match="injected"):
        ex.on_bar(bar)
    assert ex.reporting_failures == []  # went with its bar
    monkeypatch.setattr(ex, "_marks", marks)
    ex.on_bar(bar)
    assert [f.subject_id for f in ex.reporting_failures] == [entry.order_id]
