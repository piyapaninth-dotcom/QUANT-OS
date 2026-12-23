"""M6-S5 split tests. FIXTURES ARE HAND-WRITTEN AND SYNTHETIC: not market data, no performance meaning."""
import decimal
from dataclasses import fields, replace
from decimal import Decimal as D
from fractions import Fraction as F
from types import SimpleNamespace

import pytest

from tests.test_backtest_adapter import CONFIG, FILL_THEN_STOP, NO_FILL, mkt, ohlc, path, rules
from tests.test_backtest_dataset import T0, H, bar, build
from tests.test_paper_numeric import POL
from tests.test_strategies_trend import S
from tradeplat.backtest import split as split_mod
from tradeplat.backtest.adapter import BacktestMarket, make_decider
from tradeplat.backtest.dataset import DatasetError
from tradeplat.backtest.metrics import compute
from tradeplat.backtest.runner import run_backtest
from tradeplat.backtest.split import evaluate_split, make_split
from tradeplat.paper.exchange import PaperExchange, Status
from tradeplat.paper.fills import Side
from tradeplat.paper.ledger import CASH

# path(FILL_THEN_STOP) is 12 bars: signal at the 8th close, fill on the 9th, stop on the 10th
BARS = path(FILL_THEN_STOP)


def shifted(bars, by):
    return [replace(b, open_time=b.open_time + by * H, close_time=b.close_time + by * H) for b in bars]


TWICE = BARS + shifted(BARS, 12)  # the same hand-written path on both sides of hour 12


def evaluate(cfg, bars=TWICE, hours=12, warm=0, **kw):
    ds = build(bars)
    args = dict(strategy=S, config=CONFIG, market=mkt(), cfg=cfg, initial_cash=D(10_000), policy=POL) | kw
    return evaluate_split(ds, make_split(ds, T0 + hours * H, warm), **args)


def test_the_boundary_bar_is_in_sample_and_scored_ranges_do_not_overlap():
    ds = build(TWICE)
    s = make_split(ds, T0 + 12 * H, 3)
    assert s.in_sample == (T0 + 4 * H, T0 + 12 * H)  # 3 warm-up closes (1h..3h); the close at 12h is in-sample
    assert s.out_of_sample == (T0 + 13 * H, T0 + 24 * H)
    assert s.fingerprint == make_split(ds, T0 + 12 * H, 3).fingerprint
    others = [make_split(ds, T0 + 11 * H, 3), make_split(ds, T0 + 12 * H, 2), make_split(build(BARS), T0 + 8 * H, 3)]
    assert len({s.fingerprint} | {o.fingerprint for o in others}) == 4


@pytest.mark.parametrize("hours,warm", [(1, 0), (23, 0), (12, 11), (0, 0), (24, 0)])
def test_insufficient_periods_are_refused(hours, warm):
    with pytest.raises(DatasetError):
        make_split(build(TWICE), T0 + hours * H, warm)


def test_gaps_bad_warmup_naive_times_and_foreign_splits_are_refused(cfg):
    with pytest.raises(DatasetError):
        make_split(build([bar(0), bar(1), bar(3), bar(4), bar(5)], allow_gaps=True), T0 + 2 * H, 0)
    with pytest.raises(ValueError):
        make_split(build(TWICE), T0 + 12 * H, -1)
    with pytest.raises(ValueError):
        make_split(build(TWICE), (T0 + 12 * H).replace(tzinfo=None), 0)
    args = dict(strategy=S, config=CONFIG, market=mkt(), cfg=cfg, initial_cash=D(10_000), policy=POL)
    with pytest.raises(DatasetError):
        evaluate_split(build(BARS), make_split(build(TWICE), T0 + 8 * H, 0), **args)
    s = make_split(build(TWICE), T0 + 12 * H, 0)
    with pytest.raises(DatasetError):  # a hand-altered split
        evaluate_split(build(TWICE), replace(s, in_sample=(T0 + H, T0 + 20 * H)), **args)


def test_each_period_is_an_independent_run_with_net_round_trip_pnl(cfg):
    r = evaluate(cfg)
    a, b = r.in_sample, r.out_of_sample
    assert a.status == b.status == "verified" and a.scored_bars == b.scored_bars == 12
    assert a.run.equity == b.run.equity and a.trade_pnl == b.trade_pnl  # same path, fresh account, same config
    assert a.dataset_fingerprint != b.dataset_fingerprint
    [pnl] = a.trade_pnl
    assert F(pnl) == F(a.run.equity[-1]) - F(10_000) and pnl < 0  # fees and slippage included
    assert a.metrics.expectancy == pnl and a.metrics.win_rate == 0
    assert (r.assumed_spread_bps, r.config_hash) == (D(1), CONFIG.config_hash)
    assert not a.open_position and a.pending_orders == 0


def test_warmup_initializes_indicators_but_cannot_trade_and_is_not_scored(cfg):
    # 8 warm-up batches cover the first signal: the OOS warm-up is in-sample bars 4..11
    r = evaluate(cfg, warm=8, hours=12)
    assert r.in_sample.scored_bars == 4 and len(r.in_sample.run.equity) == 13
    assert set(r.in_sample.run.equity[:9]) == {D(10_000)}
    assert set(r.out_of_sample.run.equity[:9]) == {D(10_000)}
    assert r.out_of_sample.scored_bars == 12
    base = compute(list(r.in_sample.run.equity[8:]), list(r.in_sample.trade_pnl), 8760)
    names = [f.name for f in fields(base)]
    for name in names[:names.index("calmar_overflow") + 1]:  # the equity statistics; execution ones are added on top
        assert getattr(r.in_sample.metrics, name) == getattr(base, name)


def test_the_future_never_changes_the_in_sample_result(cfg):
    rally = BARS + [ohlc(12 + k, "109", "400", "108", "300") for k in range(12)]
    a, b = evaluate(cfg), evaluate(cfg, rally)
    assert a.in_sample == b.in_sample
    assert a.out_of_sample != b.out_of_sample


def test_an_unfilled_order_is_reported_and_an_expired_one_holds_nothing(cfg):
    resting = evaluate(cfg, path(NO_FILL) + shifted(path(NO_FILL), 11), hours=11)
    assert resting.in_sample.pending_orders == 1 and not resting.in_sample.open_position
    long = path(NO_FILL * 4)  # past the signal's six hours
    ex = PaperExchange(cfg, D(10_000), T0, POL)
    decider = make_decider(S, CONFIG, mkt(), ex, cfg)
    run_backtest(build(long), ex, lambda v: decider(v) if v.batches_seen == 8 else [])
    [rec] = decider.records
    assert ex.orders[f"{rec.trade_id}:entry"].status is Status.EXPIRED
    snap = ex.portfolio_snapshot({}, ex.now)
    assert snap.available_cash == snap.equity == D(10_000)


def test_a_failed_reconciliation_gives_no_metrics(cfg, monkeypatch):
    monkeypatch.setattr(PaperExchange, "reconcile", lambda self: ["positions: mismatch"])
    r = evaluate(cfg)
    assert r.in_sample.status == "failed_reconcile" and r.in_sample.metrics is r.out_of_sample.metrics is None


def test_the_ambient_decimal_context_changes_nothing(cfg):
    base = evaluate(cfg)
    with decimal.localcontext() as c:
        c.prec, c.rounding = 3, decimal.ROUND_UP
        assert evaluate(cfg) == base


def test_the_strategy_is_asked_only_after_the_warmup(cfg, monkeypatch):
    asked: list[int] = []

    def spy_decider(*a, **k):
        def decide(v):
            asked.append(v.batches_seen)
            return []

        decide.unready = []  # type: ignore[attr-defined]
        return decide

    monkeypatch.setattr(split_mod, "make_decider", spy_decider)
    evaluate(cfg, warm=8)
    assert asked == list(range(9, 13)) + list(range(9, 21))  # in-sample, then out-of-sample


def test_round_trips_are_separated_and_partial_fills_add_up():
    def fill(i, side, qty):
        return SimpleNamespace(fill_id=str(i), side=side, qty=D(qty), at=T0 + i * i * H)

    def entry(i, debit, credit):
        other = SimpleNamespace(account="fees", debit=D(7), credit=D(0))
        return SimpleNamespace(entry_id=str(i), lines=[SimpleNamespace(account=CASH, debit=D(debit), credit=D(credit)),
                                                       other])

    # buy 2 for 200, sell 1 for 90, sell 1 for 95 (-15); buy 1 for 100, sell 1 for 130 (+30); then an open buy
    fills = [fill(1, Side.BUY, 2), fill(2, Side.SELL, 1), fill(3, Side.SELL, 1), fill(4, Side.BUY, 1),
             fill(5, Side.SELL, 1), fill(6, Side.BUY, 1)]
    money = [(0, 200), (90, 0), (95, 0), (0, 100), (130, 0), (0, 50)]
    ex = SimpleNamespace(fills=fills, ledger=SimpleNamespace(entries=[entry(i + 1, *m) for i, m in enumerate(money)]))
    # first entry fill to final exit fill: hours 1..9, then 16..25
    assert split_mod._round_trips(ex) == ([D(-15), D(30)], [8 * 3600, 9 * 3600])


def test_the_boundary_is_part_of_the_identity_and_the_market_symbol_must_match(cfg):
    ds = build(TWICE)
    a, b = make_split(ds, T0 + 12 * H, 0), make_split(ds, T0 + 12 * H + H / 2, 0)
    assert (a.in_sample, a.out_of_sample) == (b.in_sample, b.out_of_sample) and a.fingerprint != b.fingerprint
    with pytest.raises(DatasetError):
        evaluate(cfg, market=BacktestMarket("ETHUSDT", rules(), D(1)))
