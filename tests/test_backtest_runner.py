"""M6-S3 tests. FIXTURES ARE HAND-WRITTEN AND SYNTHETIC: not market data, no performance meaning."""
from datetime import timedelta
from decimal import Decimal as D

import pytest

from tests.conftest import proposal_dict
from tests.test_backtest_dataset import T0, H, bar, build
from tests.test_paper_numeric import POL
from tradeplat.backtest.clock import ClockError
from tradeplat.backtest.metrics import compute
from tradeplat.backtest.runner import Intent, run_backtest
from tradeplat.core.schemas import MarketSnapshot, SymbolRules, TradeProposal
from tradeplat.paper.exchange import PaperExchange


def px(i, o, h, lo, c):
    return bar(i, open=D(o), high=D(h), low=D(lo), close=D(c), volume=D(100))


BARS = [px(0, "100000", "100500", "99800", "100200"),
        px(1, "100200", "100600", "99900", "100100"),  # the entry is decided after bar 0 and can fill here
        px(2, "100100", "100300", "98000", "98500"),  # stop-loss 99000 is hit
        px(3, "98500", "99000", "98000", "98800")]


def market():
    return MarketSnapshot(symbol="BTCUSDT", bid=D("99999.9"), ask=D("100000.0"), quote_volume_24h=D("1e10"),
                          rules=SymbolRules(tick_size=D("0.1"), step_size=D("0.001"), min_qty=D("0.001"),
                                            max_qty=D(1000), min_notional=D(100)))


def intent(now, **over):
    ts = {"price": now - timedelta(seconds=5), "orderbook": now - timedelta(seconds=10)}
    return Intent(TradeProposal(**proposal_dict(data_timestamps=ts, **over)), market())


def decider(log=None):
    def decide(view):
        if log is not None:
            log.append((view.now, [len(view.history("BTCUSDT"))]))
        return [intent(view.now)] if view.batches_seen == 1 else []
    return decide


def go(cfg, bars=BARS, decide=None):
    ex = PaperExchange(cfg, D(10_000), T0, POL)
    return ex, run_backtest(build(bars), ex, decide or decider())


def test_entry_decided_on_a_view_fills_only_on_a_later_bar(cfg):
    ex, r = go(cfg)
    assert r.approved == 1 and r.rejected == 0
    buys = [f for f in ex.fills if f.side.value == "BUY"]
    assert buys and all(f.at >= T0 + 2 * H for f in buys)  # bar 0 closes T0+1h, bar 1 T0+2h
    assert r.equity[0] == D(10_000) and len(r.equity) == 5  # start point + one per batch


def test_stop_loss_loses_money_and_every_cost_is_in_equity(cfg):
    ex, r = go(cfg)
    assert r.equity[-1] < r.equity[0]  # fees and slippage mean the stopped trade loses more than the stop distance
    assert r.reconciled and ex.reconcile() == []
    assert r.gross_realized_by_bar and r.gross_realized_by_bar[0] < 0
    m = compute(list(r.equity), list(r.gross_realized_by_bar), 8760)
    assert m.net_return < 0 and m.max_drawdown > 0


def test_identical_inputs_give_identical_results(cfg):
    _, a = go(cfg)
    _, b = go(cfg)
    assert a == b and a.head_id == b.head_id and len(a.dataset_fingerprint) == 64


def test_decide_sees_only_published_bars(cfg):
    seen = []
    go(cfg, decide=decider(seen))
    assert [n for _, [n] in seen] == [1, 2, 3, 4]  # one more bar per view, never ahead


def test_a_risk_rejection_is_counted_and_blocks_the_order(cfg):
    def greedy(view):
        return [intent(view.now, proposed_position_size="5")] if view.batches_seen == 1 else []
    ex, r = go(cfg, decide=greedy)
    assert r.rejected == 1 and r.approved == 0 and not ex.fills and r.equity[-1] == r.equity[0]


def test_a_dataset_that_starts_before_the_exchange_is_refused(cfg):
    ex = PaperExchange(cfg, D(10_000), T0 + 10 * H, POL)
    with pytest.raises(ClockError):
        run_backtest(build(BARS), ex, lambda v: [])


def test_an_intent_expiry_reaches_the_order_and_ends_it(cfg):
    from dataclasses import replace

    from tradeplat.paper.exchange import Status
    from tradeplat.paper.fills import OrderType
    above = [px(i, "101000", "101500", "100500", "101000") for i in range(6)]  # never trades down to the 100000 limit

    def run(expires):
        def decide(view):
            if view.batches_seen != 1:
                return []
            return [replace(intent(view.now), kind=OrderType.LIMIT, expires_at=expires)]
        ex, r = go(cfg, above, decide)
        return ex.orders["t-00000001:entry"].status, r
    status, r = run(T0 + 3 * H)
    assert status is Status.EXPIRED and r.verified
    assert run(None)[0] is Status.OPEN
