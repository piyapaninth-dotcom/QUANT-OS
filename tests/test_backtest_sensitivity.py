"""M6-S8-C sensitivity evaluation tests. FIXTURES ARE HAND-WRITTEN AND SYNTHETIC: not market data, no performance
meaning. Every 12-bar block gives the base configuration one losing round trip; rsi_lower=94 never trades."""
import decimal
from decimal import Decimal as D
from types import SimpleNamespace

import pytest

from tests.test_backtest_adapter import mkt, ohlc, rules
from tests.test_backtest_dataset import build
from tests.test_backtest_selection import BARS, TRADER, WINDOWS
from tests.test_paper_numeric import POL
from tests.test_strategies_trend import S
from tradeplat.backtest import selection as sel
from tradeplat.backtest import sensitivity as sn
from tradeplat.backtest import sensitivity_grid as sg
from tradeplat.backtest.adapter import BacktestMarket
from tradeplat.paper.exchange import PaperExchange


def grid(parameters, mode=sg.ONE_AT_A_TIME):
    return sg.expand(sg.SensitivityGridConfig.of(TRADER, parameters, mode, 50), S)


def run(cfg, g, bars=BARS, market=None):
    return sn.evaluate_sensitivity(build(bars), WINDOWS, g, strategy=S, market=market or mkt(), cfg=cfg,
                                   initial_cash=D(10_000), policy=POL)


def test_every_valid_config_runs_on_train_and_validation_against_the_same_segment_base(cfg):
    g = grid({"rsi_lower": [94.0], "ema_fast": [9]})  # ema_fast=9 >= ema_slow is refused
    r = run(cfg, g)
    assert [e.code for e in r.grid.entries] == ["valid", "invalid_config", "valid"] and r.runs_attempted == 4
    base_t, idle_t, base_v, idle_v = r.cells
    assert [(c.fold, c.segment) for c in r.cells] == [(0, "train")] * 2 + [(0, "validation")] * 2
    assert base_t.trades == 1 and base_t.net_return < 0 and base_t.net_return_vs_base == 0 == base_t.trades_vs_base
    assert idle_t.trades == 0 and idle_t.net_return == 0 and idle_t.net_return_vs_base == -base_t.net_return
    assert idle_t.trades_vs_base == -1 and idle_t.max_drawdown_vs_base == -base_t.max_drawdown
    assert idle_t.evaluation.code == "eligible" and r.interactions == ()


def test_the_test_segment_is_never_read_or_run(cfg, monkeypatch):
    seen: list[int] = []
    real = sel.run_period

    def spy(name, dataset, part, warm, **kw):
        assert " test" not in name
        seen.append(int((part[-1][0].open_time - BARS[0].open_time).total_seconds() // 3600))
        return real(name, dataset, part, warm, **kw)

    monkeypatch.setattr(sel, "run_period", spy)
    g = grid({"rsi_lower": [94.0]})
    a = run(cfg, g)
    assert max(seen) == 35  # the last validation bar; test is 36..47
    crash = BARS[:36] + [ohlc(36 + k, "109", "109", "1", "2") for k in range(12)]
    b = run(cfg, g, crash)
    assert a.cells == b.cells and a.dataset_fingerprint != b.dataset_fingerprint


def test_failures_stay_listed_without_values(cfg, monkeypatch):
    g = grid({"ema_slow": [40]})  # cannot warm up
    r = run(cfg, g)
    assert [c.evaluation.code for c in r.cells[:2]] == ["eligible", "insufficient_warmup"]
    assert r.cells[1].net_return is None and r.cells[1].net_return_vs_base is None and r.cells[1].trades_vs_base is None
    monkeypatch.setattr(PaperExchange, "reconcile", lambda self: ["positions: mismatch"])
    r = run(cfg, grid({"rsi_lower": [94.0]}))
    assert {c.evaluation.code for c in r.cells} == {"not_verified"} and all(c.net_return is None for c in r.cells)


def test_interactions_need_the_single_changes_and_use_the_same_segment(cfg):
    full = run(cfg, grid({"rsi_lower": [50.0, 94.0], "rsi_upper": [95.0, 96.0]}, sg.FULL_GRID))
    assert len(full.interactions) == 2 * 3 and {i.code for i in full.interactions} == {"ok"}
    assert {i.value for i in full.interactions} == {D(0)}  # rsi_upper changes nothing on this path
    assert full.interactions[0].first == ("rsi_lower", 94.0) and full.interactions[0].second == ("rsi_upper", 96.0)
    bare = run(cfg, grid({"rsi_lower": [94.0], "rsi_upper": [96.0]}, sg.FULL_GRID))
    assert {(i.code, i.value) for i in bare.interactions} == {("missing_config", None)}


def test_difference_in_differences_hand_calculated():
    g = grid({"rsi_lower": [50.0, 94.0], "rsi_upper": [95.0, 96.0]}, sg.FULL_GRID)
    by = {tuple(sorted(dict(c).items())): e.fingerprint for e in g.entries for c in e.requested_as if c}
    ab = by[(("rsi_lower", 94.0), ("rsi_upper", 96.0))]
    a = by[(("rsi_lower", 94.0), ("rsi_upper", 95.0))]
    b = by[(("rsi_lower", 50.0), ("rsi_upper", 96.0))]
    values = {ab: "0.10", a: "0.03", b: "-0.02", g.base_fingerprint: "0.01"}
    cells = tuple(SimpleNamespace(config=k, fold=0, segment=s, net_return=D(v), max_drawdown=D(v),
                                  trades=None if k == b else 1)
                  for k, v in values.items() for s in ("train", "validation"))
    out = {(i.metric, i.segment): i for i in sn._interactions(g, cells, 1)}
    # (0.10 - 0.03) - (-0.02 - 0.01) = 0.10
    assert out["net_return", "train"].value == D("0.10") and out["max_drawdown", "validation"].value == D("0.10")
    assert (out["trades", "train"].code, out["trades", "train"].value) == ("unavailable", None)


def test_repeatable_under_any_decimal_context_and_refuses_bad_input(cfg):
    g = grid({"rsi_lower": [94.0]})
    base = run(cfg, g)
    with decimal.localcontext() as c:
        c.prec, c.rounding = 3, decimal.ROUND_UP
        assert run(cfg, g) == base
    assert (base.assumed_spread_bps, base.folds) == (D(1), 1)
    with pytest.raises(ValueError):
        run(cfg, g, market=BacktestMarket("ETHUSDT", rules(), D(1)))


def test_an_integer_value_still_finds_the_float_base(cfg):
    r = run(cfg, grid({"rsi_lower": [50, 94], "rsi_upper": [95, 96]}, sg.FULL_GRID))  # the base holds 50.0 and 95.0
    assert r.interactions and {i.code for i in r.interactions} == {"ok"}


def test_a_run_that_is_not_complete_has_no_values_even_when_it_has_metrics():
    period = SimpleNamespace(metrics=SimpleNamespace(net_return=D(0), max_drawdown=D(0)), trade_pnl=())
    unready = sel.Evaluation("h", sel.UNREADY, None, period)  # type: ignore[arg-type]
    assert sn._values(unready) == (None, None, None)
