"""M6-S7-C selection tests. FIXTURES ARE HAND-WRITTEN AND SYNTHETIC: not market data, no performance meaning.

The data is the adapter tests' 12-bar path four times: the first copy is warm-up, then one block each for training,
validation and test. In every block the trading candidate makes one losing round trip; the idle one does nothing.
"""
import decimal
from dataclasses import replace
from decimal import Decimal as D

import pytest

from tests.test_backtest_adapter import FILL_THEN_STOP, BacktestMarket, mkt, ohlc, path, rules
from tests.test_backtest_dataset import H, build
from tests.test_backtest_split import shifted
from tests.test_paper_numeric import POL
from tests.test_strategies_trend import S
from tests.test_strategies_trend import cfg as tcfg
from tradeplat.backtest import selection as sel
from tradeplat.backtest.walkforward import ROLLING, WalkForwardConfig
from tradeplat.paper.exchange import PaperExchange

BARS = [b for k in range(4) for b in shifted(path(FILL_THEN_STOP), 12 * k)]
WINDOWS = WalkForwardConfig(ROLLING, 12, 12, 12, 9, warmup=12)
TRADER = tcfg(rsi_upper=95.0)
TWIN = tcfg(rsi_upper=96.0)  # behaves identically on this path: a genuine tie
IDLE = tcfg(rsi_upper=95.0, rsi_lower=94.0)  # the RSI gate never passes: no trades
SLOW = tcfg(ema_slow=40)  # needs more bars than the 13 a first decision sees


def rule(**kw):
    base = dict(train_metric="net_return", train_direction=sel.MAXIMIZE, validation_metric="net_return",
                validation_direction=sel.MAXIMIZE, top_k=2, min_trades=0)
    return sel.SelectionRule(**{**base, **kw})


def run(cfg, candidates, r=None, bars=BARS, windows=WINDOWS):
    return sel.evaluate_walkforward(build(bars), windows, r or rule(), strategy=S, candidates=candidates, market=mkt(),
                                    cfg=cfg, initial_cash=D(10_000), policy=POL)


def codes(evals):
    return {e.config_hash: e.code for e in evals}


def test_the_better_candidate_is_selected_and_run_once_on_the_test_segment(cfg):
    [fold] = run(cfg, [TRADER, IDLE]).folds
    assert fold.train_ranking == fold.validation_ranking == (IDLE.config_hash, TRADER.config_hash)  # flat beats a loss
    assert fold.selected == IDLE.config_hash and fold.status == "selected" and not fold.tie_broken
    assert fold.test.config_hash == IDLE.config_hash and fold.test.period.scored_bars == 12
    assert fold.test.score == 0


def test_direction_and_top_k_decide_who_reaches_validation(cfg):
    [fold] = run(cfg, [TRADER, IDLE], rule(train_direction=sel.MINIMIZE, top_k=1)).folds
    assert [e.config_hash for e in fold.validation] == [TRADER.config_hash] and fold.selected == TRADER.config_hash
    assert fold.test.score < 0 and len(fold.test.period.trade_pnl) == 1


def test_validation_has_the_last_word(cfg):
    [fold] = run(cfg, [TRADER, IDLE], rule(validation_direction=sel.MINIMIZE)).folds
    assert fold.train_ranking[0] == IDLE.config_hash and fold.selected == TRADER.config_hash


def test_ties_go_to_the_smaller_hash_whatever_the_order(cfg):
    a, b = run(cfg, [TRADER, TWIN]), run(cfg, [TWIN, TRADER])
    assert a == b
    [fold] = a.folds
    assert fold.tie_broken and fold.selected == min(TRADER.config_hash, TWIN.config_hash)
    assert a.candidate_hashes == tuple(sorted([TRADER.config_hash, TWIN.config_hash]))


def test_ineligible_candidates_stay_visible_and_no_selection_skips_the_test(cfg, monkeypatch):
    [fold] = run(cfg, [TRADER, IDLE, SLOW]).folds
    assert codes(fold.train) == {TRADER.config_hash: "eligible", IDLE.config_hash: "eligible",
                                 SLOW.config_hash: "insufficient_warmup"}
    [fold] = run(cfg, [TRADER, IDLE], rule(min_trades=1)).folds
    assert codes(fold.train)[IDLE.config_hash] == "too_few_trades" and fold.selected == TRADER.config_hash
    [fold] = run(cfg, [IDLE], rule(validation_metric="win_rate")).folds
    assert codes(fold.validation) == {IDLE.config_hash: "metric_unavailable"}
    assert fold.status == "no_selection" and fold.test is None
    monkeypatch.setattr(PaperExchange, "reconcile", lambda self: ["positions: mismatch"])
    [fold] = run(cfg, [TRADER]).folds
    assert codes(fold.train) == {TRADER.config_hash: "not_verified"} and fold.validation == () and fold.test is None


def test_a_raising_evaluation_is_recorded_not_dropped(cfg, monkeypatch):
    def boom(*a, **k):
        raise ValueError("secret detail")
    monkeypatch.setattr(sel, "run_period", boom)
    [fold] = run(cfg, [TRADER]).folds
    assert fold.train[0].code == "error" and fold.train[0].error == "ValueError" and fold.status == "no_selection"


def test_test_bars_cannot_change_any_choice(cfg):
    crash = BARS[:36] + [ohlc(36 + k, "109", "109", "1", "2") for k in range(12)]
    rally = BARS[:36] + [ohlc(36 + k, "109", "400", "108", "300") for k in range(12)]
    a, b, c = (run(cfg, [TRADER, IDLE], rule(train_direction=sel.MINIMIZE, top_k=1), bars=x).folds[0]
               for x in (BARS, crash, rally))
    for f in (b, c):
        assert (f.train, f.train_ranking, f.validation, f.validation_ranking, f.selected) == (
            a.train, a.train_ranking, a.validation, a.validation_ranking, a.selected)
        assert f.test.period.dataset_fingerprint != a.test.period.dataset_fingerprint


def test_each_fold_is_run_on_its_own_window_and_warmup_is_not_scored(cfg):
    bars = BARS + shifted(path(FILL_THEN_STOP), 48) + [ohlc(60 + k, "100", "100", "100", "100") for k in range(4)]
    r = run(cfg, [TRADER], bars=bars)
    assert len(r.folds) == 2 and r.unused_trailing == 4
    for fold in r.folds:
        for e in (fold.train[0], fold.validation[0], fold.test):
            assert e.period.scored_bars == 12 and len(e.period.run.equity) == 25  # 12 warm-up + 12 scored, plus start
            assert set(e.period.run.equity[:13]) == {D(10_000)}
    assert r.folds[0].validation[0].period.run.equity == r.folds[1].train[0].period.run.equity  # the same bars


def test_warmup_need_comes_from_the_indicators_not_from_the_declared_history(cfg):
    short = WalkForwardConfig(ROLLING, 12, 12, 12, 1, warmup=4)  # declares 1; ema_slow=6 needs 6 bars, 5 are visible
    [fold, *_] = run(cfg, [TRADER], windows=short).folds
    assert fold.train[0].code == "insufficient_warmup" and fold.status == "no_selection"
    enough = WalkForwardConfig(ROLLING, 12, 12, 12, 1, warmup=5)
    assert run(cfg, [TRADER], windows=enough).folds[0].train[0].code == "eligible"


def test_bad_inputs_are_refused_and_repeats_are_identical_under_any_decimal_context(cfg):
    for candidates in ([], [TRADER, TRADER]):
        with pytest.raises(ValueError):
            run(cfg, candidates)
    for bad in (dict(train_metric="vibes"), dict(validation_direction="up"), dict(top_k=0), dict(min_trades=-1),
                dict(top_k=True), dict(train_metric="calmar_overflow")):
        with pytest.raises(ValueError):
            rule(**bad)
    with pytest.raises(ValueError):
        run(cfg, [replace(TRADER, strategy_version="2")])
    base = run(cfg, [TRADER, IDLE])
    with decimal.localcontext() as c:
        c.prec, c.rounding = 3, decimal.ROUND_UP
        assert run(cfg, [TRADER, IDLE]) == base


def test_every_run_gets_exactly_its_own_segment_and_the_market_symbol_must_match(cfg, monkeypatch):
    seen: list[tuple[str, int, int]] = []
    real = sel.run_period

    def spy(name, dataset, part, warm, **kw):
        seen.append((name, int((part[0][0].open_time - BARS[0].open_time) / H), len(part)))
        return real(name, dataset, part, warm, **kw)

    monkeypatch.setattr(sel, "run_period", spy)
    run(cfg, [TRADER])
    assert seen == [("fold 0 train", 0, 24), ("fold 0 validation", 12, 24), ("fold 0 test", 24, 24)]
    with pytest.raises(ValueError):
        sel.evaluate_walkforward(build(BARS), WINDOWS, rule(), strategy=S, candidates=[TRADER],
                                 market=BacktestMarket("ETHUSDT", rules(), D(1)), cfg=cfg, initial_cash=D(10_000),
                                 policy=POL)


def test_only_numeric_metrics_can_rank():
    for name in ("undefined", "calmar_overflow", "nope"):
        for field in ("train_metric", "validation_metric"):
            with pytest.raises(ValueError):
                rule(**{field: name})
    assert rule(train_metric="excess_return").train_metric == "excess_return"
