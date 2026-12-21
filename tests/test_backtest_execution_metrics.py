"""M6-C2 execution metrics. Expected values are worked out by hand with Fractions; all data is synthetic."""
import decimal
from decimal import Decimal as D
from fractions import Fraction as F

import pytest

from tests.test_backtest_adapter import FILL_THEN_STOP, NO_FILL, path
from tests.test_backtest_dataset import T0, H
from tests.test_backtest_split import evaluate, shifted
from tradeplat.backtest import metrics as m
from tradeplat.paper.ledger import FEES

BASE = m.compute([D(1000), D(1000)], [], 8760)


def ex(buy, qty, price, ref, fee, hour):
    return m.Execution(buy, D(qty), D(price), D(ref), D(fee), T0 + hour * H)


def add(equity, pnl=(), holding=(), execs=(), closes=("100",), first_open="100", **kw):
    args = dict(bar_seconds=3600, fee_rate=D("0.001"), slippage_bps=D(10)) | kw
    return m.add_execution(BASE, equity=[D(e) for e in equity], trade_pnl=[D(p) for p in pnl],
                           holding_seconds=list(holding), executions=list(execs),
                           closes=[(T0 + (i + 1) * H, D(c)) for i, c in enumerate(closes)],
                           first_open=D(first_open), **args)


def dec(f):
    return m._dec(f)


def test_a_round_trip_with_partial_exits_by_hand():
    # buy 2 at 101 (reference 100), sell 1 at 109 (110), sell 1 at 119 (120); fees 1 each
    r = add(["1000", "1010", "1020", "1023"], pnl=["23"], holding=[7200],
            execs=[ex(True, "2", "101", "100", "1", 1), ex(False, "1", "109", "110", "1", 2),
                   ex(False, "1", "119", "120", "1", 3)], closes=["105", "110", "120"])
    # costs: fees 3 + slippage 2*1 + 1 + 1 = 7
    assert r.gross_return == dec(F(23, 1000) + F(7, 1000))
    exposure = [F(210, 1010), F(110, 1020), F(0)]
    assert r.average_exposure == dec(sum(exposure) / 3) and r.max_exposure == dec(F(210, 1010))
    assert r.turnover == dec(F(202 + 109 + 119) / F(1010 + 1020 + 1023, 3))
    assert (r.average_win, r.average_loss, r.breakeven_trades) == (D(23), None, 0)
    assert r.average_holding_seconds == D(7200)
    assert r.trades_per_year == dec(1 / F(3, 24) * F(1461, 4))  # one trade in three hours
    entry = F(100) * F(1001, 1000) * F(1001, 1000)
    assert r.benchmark_return == dec(F(120) / entry - 1) and r.excess_return == dec(F(23, 1000) - (F(120) / entry - 1))
    assert r.undefined == (("average_loss", "no_losing_trades"),)


def test_winners_losers_and_breakeven_are_separated():
    r = add(["1000", "1000"], pnl=["10", "30", "-5", "0"], holding=[60, 120, 180, 0])
    assert (r.average_win, r.average_loss, r.breakeven_trades) == (D(20), D(-5), 1)
    assert r.average_holding_seconds == D(90) and r.undefined == ()


def test_no_trades_and_an_open_position():
    r = add(["1000", "1005"], execs=[ex(True, "1", "100", "100", "0", 1)], closes=["105"])
    assert r.average_exposure == r.max_exposure == dec(F(105, 1005)) and r.turnover == dec(F(100, 1005))
    assert (r.average_win, r.average_loss, r.average_holding_seconds, r.trades_per_year) == (None, None, None, 0)
    assert {n for n, _ in r.undefined} == {"average_win", "average_loss", "average_holding_seconds"}


def test_bad_alignment_and_non_positive_equity_are_refused():
    for bad in (dict(equity=["1000"]), dict(equity=["1000", "0"]), dict(equity=["-1", "5"]),
                dict(equity=["1", "1"], closes=()), dict(equity=["1"], closes=()),
                dict(equity=["1", "1", "1"]), dict(equity=["1", "1"], pnl=["1"]),
                dict(equity=["1", "1"], execs=[ex(True, "1", "1", "1", "0", 2)])):
        with pytest.raises(ValueError):
            add(**bad)


def test_the_decimal_context_changes_nothing_and_is_left_alone():
    args = dict(equity=["1000", "1001", "1002"], closes=["100", "103"], execs=[ex(True, "1", "101", "100", "1", 1)])
    base = add(**args)
    with decimal.localcontext() as c:
        c.prec = 2
        c.clear_flags()
        assert add(**args) == base and c.prec == 2 and not any(c.flags.values())


def test_a_real_run_matches_the_ledger_and_the_bars(cfg):
    a = evaluate(cfg).in_sample
    got = a.metrics
    [pnl] = a.trade_pnl
    assert got.average_loss == pnl and got.average_win is None and got.average_holding_seconds == 3600
    assert got.gross_return > got.net_return and got.max_exposure > 0
    bars = path(FILL_THEN_STOP)
    entry = F(bars[0].open) * (1 + F(cfg.slippage_bps) / 10_000) * (1 + F(cfg.taker_fee_rate))
    assert got.benchmark_return == dec(F(bars[-1].close) / entry - 1)


def test_gross_return_adds_back_exactly_the_posted_fees_and_the_slippage(cfg, monkeypatch):
    seen = {}
    from tradeplat.backtest import split as split_mod
    real = split_mod._executions

    def spy(exchange, bars):
        seen["fees"] = sum(F(x.debit) for e in exchange.ledger.entries for x in e.lines if x.account == FEES)
        seen["x"] = real(exchange, bars)
        return seen["x"]

    monkeypatch.setattr(split_mod, "_executions", spy)
    got = evaluate(cfg).out_of_sample.metrics
    slip = sum(F(x.qty) * (F(x.price) - F(x.reference) if x.buy else F(x.reference) - F(x.price)) for x in seen["x"])
    assert seen["fees"] > 0 and slip > 0  # the stop sell pays slippage
    assert abs(F(got.gross_return) - F(got.net_return) - (seen["fees"] + slip) / 10_000) < F(1, 10**24)


def test_a_pending_order_is_not_an_execution(cfg):
    got = evaluate(cfg, path(NO_FILL) + shifted(path(NO_FILL), 11), hours=11).in_sample.metrics
    assert got.turnover == 0 == got.max_exposure and got.gross_return == got.net_return == 0


def test_the_benchmark_starts_at_the_first_scored_open_after_warmup(cfg):
    got = evaluate(cfg, warm=9).in_sample.metrics  # the first scored bar is bar 9, which opens high and closes low
    bars = path(FILL_THEN_STOP)
    assert bars[9].open != bars[9].close
    entry = F(bars[9].open) * (1 + F(cfg.slippage_bps) / 10_000) * (1 + F(cfg.taker_fee_rate))
    assert got.benchmark_return == dec(F(bars[-1].close) / entry - 1)
