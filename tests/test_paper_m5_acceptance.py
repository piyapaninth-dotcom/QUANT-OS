"""Milestone 5 acceptance through the stored journal (SQLite, and PostgreSQL where CI provides it). Every expected
number below was worked out by hand: fee 0.1%, slippage 5 bps, tick 0.1, at most 10% of a bar's volume."""
# ruff: noqa: E501, SLF001
from decimal import Decimal as D

from tests.conftest import NOW, proposal_dict
from tests.test_paper_exchange_journal import H
from tests.test_paper_journal_sql import count, sql_make
from tests.test_paper_numeric import POL, _bar, _market
from tradeplat.core.schemas import TradeProposal
from tradeplat.paper.fills import OrderType
from tradeplat.paper.journal_sql import SqlJournal
from tradeplat.paper.ledger import CASH, FEES, REALIZED
from tradeplat.paper.rebuild import rebuild_exchange

BARS = [  # partial buy, rest of the buy, partial take-profit, stop for what is left
    _bar(0, "100000", "100500", "99500", "100200", v="0.06"),
    _bar(1, "100100", "100600", "99600", "100300", v="0.04"),
    _bar(2, "102000", "103500", "101800", "103200", v="0.04"),
    _bar(3, "99500", "99600", "98900", "99000"),
]


def buy(ex, trade, now, **over):
    over.setdefault("data_timestamps", {"price": now})
    return ex.submit_entry(TradeProposal(**proposal_dict(trade_id=trade, **over)), _market("0.001", "0.1"),
                           kind=OrderType.MARKET, now=now, marks={})


def money(ex):
    return ex.cash, -ex.ledger.balance(REALIZED), ex.ledger.balance(FEES)


def test_full_lifecycle_replay_and_restart(cfg, migrated_db):
    ex, j, sm, genesis = sql_make(cfg, migrated_db)
    decision, _ = buy(ex, "t-00000001", NOW)
    assert decision.approved
    fills = [f for bar in BARS for f in ex.on_bar(bar)]
    assert [(str(f.side), f.qty, f.price, f.fee) for f in fills] == [
        ("BUY", D("0.006"), D("100050"), D("0.6003")),
        ("BUY", D("0.004"), D("100150.1"), D("0.4006004")),
        ("SELL", D("0.004"), D("103000"), D("0.412")),
        ("SELL", D("0.006"), D("98950.5"), D("0.593703"))]
    # cash 10000 - 600.9003 - 401.0010004 + 411.588 + 593.109297; gross P&L 4.8026; fees 2.0066034
    assert money(ex) == (D("10002.7959966"), D("4.8026"), D("2.0066034"))
    assert ex.ledger.balance(CASH) == ex.cash and ex.positions["BTCUSDT"].qty == 0 and ex.reconcile() == []
    assert [o.order_id for o in ex.orders.values() if o.status in ("OPEN", "PARTIALLY_FILLED")] == []

    before = (count(sm), j.head_hash, money(ex), len(ex.fills), len(ex.order_events.events), len(ex.risk_events))
    for bar in BARS:
        assert ex.on_bar(bar) == []
    buy(ex, "t-00000001", NOW)
    assert (count(sm), j.head_hash, money(ex), len(ex.fills), len(ex.order_events.events), len(ex.risk_events)) == before

    back = rebuild_exchange(SqlJournal.open(sm, genesis), cfg, POL, participation=ex.participation, allowed=frozenset())
    assert money(back) == money(ex) and back.reconcile() == [] and back._reserved() == ex._reserved() == 0
    assert {k: (o.status, o.filled_qty) for k, o in back.orders.items()} == {k: (o.status, o.filled_qty) for k, o in ex.orders.items()}


def test_a_new_trade_after_that_lifecycle_is_not_disturbed_by_its_old_orders(cfg, migrated_db):
    ex, _, _, _ = sql_make(cfg, migrated_db)
    buy(ex, "t-00000001", NOW)
    for bar in BARS:
        ex.on_bar(bar)
    decision, _ = buy(ex, "t-00000002", NOW + 4 * H, proposed_entry="99000", proposed_stop_loss="98000",
                      proposed_take_profit="102000")
    assert decision.approved, decision.violations
    ex.on_bar(_bar(4, "99000", "99200", "98900", "99000"))  # below the OLD stop, above the new one
    ex.on_bar(_bar(5, "99000", "99200", "98900", "99000"))
    assert ex.reconcile() == [] and ex.positions["BTCUSDT"].qty == D("0.010")


def test_a_rejected_order_is_stored_and_can_never_fill(cfg, migrated_db):
    ex, _, sm, genesis = sql_make(cfg, migrated_db)
    decision, order = buy(ex, "t-00000009", NOW, proposed_position_size="0.5")
    assert not decision.approved and order is None and ex.orders == {} and ex._reserved() == 0
    head = count(sm)
    assert not buy(ex, "t-00000009", NOW, proposed_position_size="0.5")[0].approved and count(sm) == head
    assert ex.on_bar(BARS[0]) == [] and ex.cash == D(10_000) and ex.reconcile() == []
    back = rebuild_exchange(SqlJournal.open(sm, genesis), cfg, POL, participation=ex.participation, allowed=frozenset())
    assert [e.fingerprint for e in back.risk_events] == [e.fingerprint for e in ex.risk_events] and len(back.risk_events) == 1 and back.orders == {}
