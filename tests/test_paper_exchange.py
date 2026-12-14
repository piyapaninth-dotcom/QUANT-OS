from datetime import timedelta
from decimal import Decimal as D

import pytest

from tests.conftest import NOW, proposal_dict
from tradeplat.core.schemas import TradeProposal
from tradeplat.paper.exchange import PaperExchange, Status
from tradeplat.paper.fills import Bar, OrderType, Side, fill_price
from tradeplat.paper.ledger import CAPITAL, CASH, Entry, Ledger, LedgerError, Line

H = timedelta(hours=1)


def bar(i, o, h, lo, c, vol="100", closed=True):
    t = NOW + i * H
    return Bar("BTCUSDT", "1h", t, t + H, D(o), D(h), D(lo), D(c), D(vol), closed)


@pytest.fixture
def ex(cfg):
    return PaperExchange(cfg, D(10_000), NOW)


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
    ex.halt()
    d, o = enter(ex, market, trade_id="t-00000002")
    assert o is None and "kill_switch_engaged" in d.violations
    assert len(ex.on_bar(bar(1, "101000", "103500", "100900", "103200"))) == 1  # take-profit still fills


def test_second_entry_while_one_is_pending_is_rejected(ex, market):
    enter(ex, market)
    d, o = enter(ex, market, trade_id="t-00000002")
    assert o is None and "entry_order_already_pending" in d.violations


def test_same_proposal_twice_is_a_duplicate(ex, market):
    enter(ex, market)
    d, o = enter(ex, market)
    assert o is None and "duplicate_trade_id" in d.violations


def test_expired_entry_cancels_its_protective_orders(ex, market):
    _, o = ex.submit_entry(TradeProposal(**proposal_dict()), market, kind=OrderType.LIMIT, now=NOW, marks={},
                           expires_at=NOW + H)
    ex.on_bar(bar(1, "100500", "101000", "99900", "100800"))  # opens at the expiry time: no fill
    assert o.status is Status.EXPIRED and not ex.fills
    assert all(x.status is Status.CANCELED for x in ex.orders.values() if x.parent_id)


def test_close_position_sells_at_market(ex, market):
    enter(ex, market)
    ex.on_bar(bar(0, "100500", "101000", "99900", "100800"))
    ex.close_position("BTCUSDT", NOW + H, D("0.001"))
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
