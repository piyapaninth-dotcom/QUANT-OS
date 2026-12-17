from datetime import timedelta
from decimal import Decimal as D

import pytest

from tests.conftest import NOW, proposal_dict
from tradeplat.core.schemas import TradeProposal
from tradeplat.paper.exchange import PaperExchange, Status
from tradeplat.paper.fills import Bar, OrderType, Side, fill_price
from tradeplat.paper.ledger import CAPITAL, CASH, Entry, Ledger, LedgerError, Line
from tradeplat.paper.numeric import NumericPolicy

H = timedelta(hours=1)


def bar(i, o, h, lo, c, vol="100", closed=True):
    t = NOW + i * H
    return Bar("BTCUSDT", "1h", t, t + H, D(o), D(h), D(lo), D(c), D(vol), closed)


# Test-only values: the real precision and limits are owner decisions and live in configuration.
POLICY = NumericPolicy(D("1e-8"), D("1e9"), D("1e9"), D("1e12"))


@pytest.fixture
def ex(cfg):
    return PaperExchange(cfg, D(10_000), NOW, POLICY)


def enter(ex, market, kind=OrderType.LIMIT, **over):
    marks = {"BTCUSDT": D("100000")}
    return ex.submit_entry(TradeProposal(**proposal_dict(**over)), market, kind=kind, now=NOW, marks=marks)


def test_lifecycle_take_profit_reconciles_to_the_cent(ex, market):
    d, entry = enter(ex, market)
    assert d.approved and entry is not None
    (f1,) = ex.on_bar(bar(0, "100500", "101000", "99900", "100800"))
    assert (f1.price, f1.qty, f1.fee) == (D("100000"), D("0.010"), D("1.00000"))
    assert ex.cash == D("8999.00000")  # 10000 - 1000 - 1 fee
    (f2,) = ex.on_bar(bar(1, "101000", "103500", "100900", "103200"))  # protective orders armed from this bar
    assert (f2.side, f2.price, f2.fee) == (Side.SELL, D("103000"), D("1.03000"))
    assert ex.cash == D("10027.97000")  # +1030 - 1.03 fee: net +27.97 = 30 gross - 1 - 1.03
    assert ex.positions["BTCUSDT"].qty == 0
    assert ex.ledger.realized_net_since(NOW) == D("27.97000")
    assert {o.status for o in ex.orders.values()} == {Status.FILLED, Status.CANCELED}
    assert ex.reconcile() == []


def test_entry_and_protection_never_fill_in_the_same_bar(ex, market):
    enter(ex, market)
    fills = ex.on_bar(bar(0, "100500", "104000", "98000", "99000"))  # touches both SL and TP, but only the entry fills
    assert [f.side for f in fills] == [Side.BUY]


def test_stop_and_target_in_one_bar_stop_wins(ex, market):
    enter(ex, market)
    ex.on_bar(bar(0, "100500", "101000", "99900", "100800"))
    (f,) = ex.on_bar(bar(1, "101000", "104000", "98000", "100000"))
    assert f.price == D("99000") * (1 - D("0.0005"))  # 5 bps slippage on the stop
    assert ex.ledger.realized_net_since(NOW) < 0 and ex.reconcile() == []


def test_gap_through_stop_fills_at_the_open(ex, market):
    enter(ex, market)
    ex.on_bar(bar(0, "100500", "101000", "99900", "100800"))
    (f,) = ex.on_bar(bar(1, "98000", "98500", "97000", "97500"))
    assert f.price == D("98000") * (1 - D("0.0005"))


def test_limit_touch_does_not_fill_but_trading_through_does(ex, market):
    _, o = enter(ex, market)
    assert ex.on_bar(bar(0, "100500", "101000", "100000", "100800")) == []  # low == limit: touch only
    assert o.status is Status.OPEN
    assert len(ex.on_bar(bar(1, "100500", "101000", "99999.9", "100800"))) == 1


def test_market_entry_pays_slippage_at_next_open(ex, market):
    enter(ex, market, kind=OrderType.MARKET)
    (f,) = ex.on_bar(bar(0, "100000", "100500", "99800", "100200"))
    assert f.price == D("100050") and f.fee == D("100050") * D("0.010") * D("0.001")


def test_partial_fill_is_capped_by_bar_volume_then_completes(ex, market):
    _, o = enter(ex, market)
    (a,) = ex.on_bar(bar(0, "100500", "101000", "99900", "100800", vol="0.05"))  # 10% of 0.05 = 0.005
    assert a.qty == D("0.005") and o.status is Status.PARTIALLY_FILLED
    (b,) = ex.on_bar(bar(1, "100500", "101000", "99900", "100800", vol="0.05"))
    assert b.qty == D("0.005") and o.status is Status.FILLED and ex.reconcile() == []


def test_replaying_a_bar_changes_nothing(ex, market):
    enter(ex, market)
    b = bar(0, "100500", "101000", "99900", "100800")
    ex.on_bar(b)
    cash, n = ex.cash, len(ex.fills)
    assert ex.on_bar(b) == [] and (ex.cash, len(ex.fills)) == (cash, n)


def test_open_candle_is_refused(ex, market):
    enter(ex, market)
    with pytest.raises(ValueError, match="open candle"):
        ex.on_bar(bar(0, "1", "1", "1", "1", closed=False))


def test_risk_rejection_blocks_the_order_and_is_recorded(ex, market):
    d, o = enter(ex, market, proposed_position_size="0.041")
    assert not d.approved and o is None and not ex.orders
    assert ex.risk_events and any(v.startswith("size_exceeds_risk_budget") for v in ex.risk_events[0].violations)


def test_halt_blocks_entries_but_not_exits(ex, market):
    enter(ex, market)
    ex.on_bar(bar(0, "100500", "101000", "99900", "100800"))
    ex.halt(now=NOW)
    d, o = enter(ex, market, trade_id="t-00000002")
    assert o is None and "kill_switch_engaged" in d.violations
    assert len(ex.on_bar(bar(1, "101000", "103500", "100900", "103200"))) == 1  # take-profit still fills


def test_second_entry_while_one_is_pending_is_rejected(ex, market):
    enter(ex, market)
    d, o = enter(ex, market, trade_id="t-00000002")
    assert o is None and "entry_order_already_pending" in d.violations


def test_same_proposal_twice_returns_the_original_submission(ex, market):
    d1, o1 = enter(ex, market)
    d2, o2 = enter(ex, market)
    assert o2 is o1 and d2 == d1 and d2.approved and len(ex.orders) == 3


def test_expired_entry_cancels_its_protective_orders(ex, market):
    _, o = ex.submit_entry(TradeProposal(**proposal_dict()), market, kind=OrderType.LIMIT, now=NOW, marks={},
                           expires_at=NOW + H)
    ex.on_bar(bar(1, "100500", "101000", "99900", "100800"))  # opens at the expiry time: no fill
    assert o.status is Status.EXPIRED and not ex.fills
    assert all(x.status is Status.CANCELED for x in ex.orders.values() if x.parent_id)


def test_close_position_sells_at_market(ex, market):
    enter(ex, market)
    ex.on_bar(bar(0, "100500", "101000", "99900", "100800"))
    ex.close_position("BTCUSDT", NOW + H, action_id=str(NOW + H), actor="t")
    (f,) = ex.on_bar(bar(1, "100800", "101000", "100500", "100900"))
    assert f.price == D("100800") * (1 - D("0.0005")) and ex.positions["BTCUSDT"].qty == 0
    assert ex.reconcile() == []


def test_reconcile_detects_tampering(ex, market):
    enter(ex, market)
    ex.on_bar(bar(0, "100500", "101000", "99900", "100800"))
    ex.positions["BTCUSDT"].qty += D("1")
    assert ex.reconcile()


def test_ledger_rejects_unbalanced_and_conflicting_replays():
    lg = Ledger()
    with pytest.raises(LedgerError):
        lg.post(Entry("a", NOW, "", (Line(CASH, debit=D(5)), Line(CAPITAL, credit=D(4)))))
    ok = Entry("b", NOW, "", (Line(CASH, debit=D(5)), Line(CAPITAL, credit=D(5))))
    assert lg.post(ok) and not lg.post(ok)
    with pytest.raises(LedgerError):
        lg.post(Entry("b", NOW, "", (Line(CASH, debit=D(6)), Line(CAPITAL, credit=D(6)))))
    assert lg.balance(CASH) == 5


def test_fill_price_rules():
    b = bar(0, "100", "110", "90", "105")
    assert fill_price(Side.BUY, OrderType.LIMIT, D("95"), b, D(5)) == D("95")
    assert fill_price(Side.BUY, OrderType.LIMIT, D("90"), b, D(5)) is None
    assert fill_price(Side.SELL, OrderType.TAKE_PROFIT, D("110"), b, D(5)) is None
    with pytest.raises(ValueError):
        fill_price(Side.SELL, OrderType.LIMIT, D("95"), b, D(5))


def _half_filled_entry(ex, market):
    _, entry = enter(ex, market)
    ex.on_bar(bar(0, "100500", "101000", "99900", "100800", vol="0.05"))  # capacity 0.005 of 0.010 at 100000
    assert entry.filled_qty == D("0.005") and entry.status is Status.PARTIALLY_FILLED
    return entry


def test_close_cancels_entry_remainder_and_exits_in_hand_computed_steps(ex, market):
    entry = _half_filled_entry(ex, market)
    close = ex.close_position("BTCUSDT", NOW + H, action_id=str(NOW + H), actor="t")
    assert entry.status is Status.CANCELED
    assert all(o.status is Status.CANCELED for o in ex.orders.values() if o.parent_id)
    (a,) = ex.on_bar(bar(1, "100800", "101000", "99900", "100900", vol="0.03"))  # capacity 0.003; limit would fill
    assert (a.side, a.qty, a.price) == (Side.SELL, D("0.003"), D("100749.6"))  # 100800 less 5 bps
    assert close.status is Status.PARTIALLY_FILLED and ex.positions["BTCUSDT"].qty == D("0.002")
    assert ex.positions["BTCUSDT"].cost == D("200")  # 500 cost, 3/5 removed
    (b,) = ex.on_bar(bar(2, "100000", "100500", "99000", "100200"))  # entry level traded through: must not buy
    assert (b.side, b.qty, b.price) == (Side.SELL, D("0.002"), D("99950"))
    assert close.status is Status.FILLED and ex.positions["BTCUSDT"].qty == 0 and entry.filled_qty == D("0.005")
    # realized (2.2488 - 0.1) - fees (0.5 + 0.3022488 + 0.1999) = 1.1466512
    assert ex.cash == D("10001.1466512") and ex.ledger.is_balanced() and ex.reconcile() == []


def test_close_twice_returns_the_same_live_order(ex, market):
    _half_filled_entry(ex, market)
    first = ex.close_position("BTCUSDT", NOW + H, action_id=str(NOW + H), actor="t")
    assert ex.close_position("BTCUSDT", NOW + 2 * H, action_id=str(NOW + 2 * H), actor="t") is first
    assert sum(o.kind is OrderType.MARKET and o.side is Side.SELL for o in ex.orders.values()) == 1


def test_close_when_flat_is_refused(ex, market):
    with pytest.raises(ValueError, match="no position"):
        ex.close_position("BTCUSDT", NOW, action_id=str(NOW), actor="t")
    enter(ex, market)
    ex.on_bar(bar(0, "100500", "101000", "99900", "100800"))
    ex.on_bar(bar(1, "101000", "103500", "100900", "103200"))  # take-profit closes it
    with pytest.raises(ValueError, match="no position"):
        ex.close_position("BTCUSDT", NOW + 2 * H, action_id=str(NOW + 2 * H), actor="t")


def test_close_works_while_halted_and_old_stop_cannot_fire(ex, market):
    _half_filled_entry(ex, market)
    ex.halt(now=NOW)
    ex.close_position("BTCUSDT", NOW + H, action_id=str(NOW + H), actor="t")
    fills = ex.on_bar(bar(1, "101000", "101500", "98000", "99000"))  # would have hit the stop at 99000
    assert [(f.side, f.price) for f in fills] == [(Side.SELL, D("101000") * (1 - D("0.0005")))]
    assert ex.positions["BTCUSDT"].qty == 0 and ex.reconcile() == []


def test_cancelled_manual_close_leaves_position_open(ex, market):
    _half_filled_entry(ex, market)
    close = ex.close_position("BTCUSDT", NOW + H, action_id=str(NOW + H), actor="t")
    ex.cancel(close.order_id, action_id="a", at=NOW, actor="test")
    assert close.status is Status.CANCELED and ex.on_bar(bar(1, "100800", "101000", "100500", "100900")) == []
    assert ex.positions["BTCUSDT"].qty == D("0.005")


def test_no_competing_order_can_join_a_live_manual_close(ex, market):
    # Public-API sequence: while a manual close is live the position is non-zero, so submit_entry is refused by
    # the risk engine (symbol_already_held) and no BUY or protective SELL can appear next to the close.
    _half_filled_entry(ex, market)
    close = ex.close_position("BTCUSDT", NOW + H, action_id=str(NOW + H), actor="t")
    ex.on_bar(bar(1, "100800", "101000", "99900", "100900", vol="0.03"))  # partial close: position 0.002 remains
    marks = {"BTCUSDT": D("100000")}
    d, o = ex.submit_entry(TradeProposal(**proposal_dict(trade_id="t-00000002")), market, kind=OrderType.LIMIT,
                           now=NOW + 2 * H, marks=marks)
    assert o is None and "symbol_already_held" in d.violations
    live = [x for x in ex.orders.values() if x.status in (Status.OPEN, Status.PARTIALLY_FILLED)]
    assert live == [close] and ex.close_position("BTCUSDT", NOW + 2 * H, action_id=str(NOW + 2 * H), actor="t") is close
    ex.on_bar(bar(2, "100000", "100500", "99000", "100200"))
    assert ex.positions["BTCUSDT"].qty == 0 and len(ex.fills) == 3 and ex.reconcile() == []
