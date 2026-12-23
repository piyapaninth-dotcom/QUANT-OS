"""M6-S7-D record tests. FIXTURES ARE HAND-WRITTEN AND SYNTHETIC: not market data, no performance meaning."""
import dataclasses
import decimal
import json
from decimal import Decimal as D
from types import SimpleNamespace

import pytest

from tests.test_backtest_adapter import FILL_THEN_STOP, mkt, ohlc, path
from tests.test_backtest_dataset import T0, H, build
from tests.test_backtest_selection import BARS, IDLE, SLOW, TRADER, WINDOWS, rule
from tests.test_backtest_split import shifted
from tests.test_paper_numeric import POL
from tests.test_strategies_trend import S
from tradeplat.backtest import selection as sel
from tradeplat.backtest import walkforward_record as wfr
from tradeplat.backtest.record import RecordError, _digest
from tradeplat.paper.exchange import PaperExchange

TWO_FOLDS = BARS + shifted(path(FILL_THEN_STOP), 48)


def make(cfg, candidates=(TRADER, IDLE), r=None, bars=TWO_FOLDS, windows=WINDOWS, created=T0):
    return wfr.record_walkforward(build(bars), windows, r or rule(), strategy=S, candidates=list(candidates),
                                  market=mkt(), cfg=cfg, initial_cash=D(10_000), policy=POL, created_at=created)


def rehash(d):
    content = json.dumps(d, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return wfr.WalkForwardRecord(content, _digest(content), T0)


def test_every_fold_and_candidate_is_kept_and_only_oos_is_summarised(cfg):
    a = make(cfg, (TRADER, IDLE, SLOW))
    d = a.data()
    assert [f["index"] for f in d["folds"]] == [0, 1] and len(d["candidates"]) == 3
    assert all(len(f["train"]) == 3 for f in d["folds"])
    assert {e["code"] for e in d["folds"][0]["train"]} == {"eligible", "insufficient_warmup"}
    assert d["out_of_sample_summary"]["folds"] == d["out_of_sample_summary"]["net_return"]["observations"] == 2
    assert d["rule"]["train_metric"] == "net_return" and d["window_config"]["warmup"] == 12
    assert d["versions"]["selection"] == 1 and d["assumptions"]["assumed_spread_bps"] == {"d": "1"}
    assert a.verified and a.folds_complete and a.metrics_available


def test_summary_keeps_every_completed_test_return_and_counts_what_it_leaves_out():
    def fold(value, code=sel.ELIGIBLE):
        period = None if value is None else SimpleNamespace(metrics=SimpleNamespace(net_return=D(value)))
        return SimpleNamespace(test=SimpleNamespace(period=period, code=code))

    folds = (fold("0.03"), fold("-0.01"), fold("0", sel.FEW_TRADES), fold("0.05", sel.NO_METRIC),
             fold("9", sel.UNREADY), fold("9", sel.ERROR), fold("9", sel.NOT_VERIFIED), fold(None, sel.ERROR),
             fold(None, sel.WARMUP), SimpleNamespace(test=None))
    # completed returns: -0.01, 0, 0.03, 0.05 -> median (0 + 0.03) / 2
    assert wfr._summary(folds) == {
        "folds": 10, "eligible": 2, "too_few_trades": 1, "metric_unavailable": 1,
        "net_return": {"observations": 4, "excluded_no_selection": 1, "excluded_failed_or_incomplete": 5,
                       "min": D("-0.01"), "median": D("0.015"), "max": D("0.05")}}
    empty = wfr._summary((SimpleNamespace(test=None),))["net_return"]
    assert (empty["observations"], empty["min"], empty["median"], empty["max"]) == (0, None, None, None)


def test_a_zero_trade_test_fold_is_summarised_and_flagged(cfg):
    flat_test = BARS[:36] + [ohlc(36 + k, "100", "100", "100", "100") for k in range(12)]
    a = make(cfg, (TRADER,), rule(min_trades=1), bars=flat_test)
    summary = a.data()["out_of_sample_summary"]
    assert summary["too_few_trades"] == 1 and summary["eligible"] == 0 and a.verified
    assert summary["net_return"]["observations"] == 1 and summary["net_return"]["median"] == {"d": "0"}


def test_no_selection_and_failed_runs_stay_and_unverify_the_record(cfg, monkeypatch):
    a = make(cfg, (SLOW,))
    d = a.data()
    assert [f["status"] for f in d["folds"]] == ["no_selection"] * 2 and d["folds"][0]["test"] is None
    assert not a.verified and not a.folds_complete
    assert d["out_of_sample_summary"]["net_return"]["excluded_no_selection"] == 2
    assert d["out_of_sample_summary"]["net_return"]["median"] is None
    zero = make(cfg, (IDLE,), rule(min_trades=0))
    assert zero.verified  # a zero-trade fold is not a failure
    real = sel.run_period

    def boom(name, *args, **kw):
        if kw["config"] == IDLE and name == "fold 1 train":
            raise ValueError("x")
        return real(name, *args, **kw)

    monkeypatch.setattr(sel, "run_period", boom)
    b = make(cfg)  # one candidate failed, the other completed: recorded, not fatal
    assert b.verified and [e["code"] for e in b.data()["folds"][1]["train"]].count("error") == 1

    def boom_test(name, *args, **kw):
        if name == "fold 1 test":
            raise ValueError("x")
        return real(name, *args, **kw)

    monkeypatch.setattr(sel, "run_period", boom_test)
    t = make(cfg)
    assert not t.verified and t.accounting_ok and t.data()["folds"][1]["test"]["code"] == "error"
    assert t.data()["out_of_sample_summary"]["net_return"]["excluded_failed_or_incomplete"] == 1
    monkeypatch.setattr(sel, "run_period", real)
    monkeypatch.setattr(PaperExchange, "reconcile", lambda self: ["positions: mismatch"])
    c = make(cfg, (TRADER,))
    assert not c.verified and not c.accounting_ok


def test_a_strategy_that_could_never_decide_is_flagged_not_counted_as_no_signal(cfg):
    flat = [ohlc(k, "100", "100", "100", "100") for k in range(48)]  # no pivots ever form
    a = make(cfg, (TRADER,), bars=flat)
    [fold] = a.data()["folds"]
    [e] = fold["train"]
    assert e["code"] == "indicator_unavailable" and e["period"]["unready_decisions"] == 12
    assert e["period"]["unready"][0][1] == ["trend"]
    assert fold["status"] == "no_selection" and not a.verified
    d = make(cfg).data()
    assert d["folds"][0]["train"][0]["period"]["unready_decisions"] == 0


def test_partly_unready_bars_are_listed_with_the_missing_input_and_do_not_disqualify(cfg):
    flat = [ohlc(k, "100", "100", "100", "100") for k in range(12)]  # a warm-up without a single pivot
    bars = flat + BARS[12:]
    e = make(cfg, (TRADER,), r=rule(), bars=bars).data()["folds"][0]["train"][0]["period"]
    assert 0 < e["unready_decisions"] < 12 and len(e["unready"]) == e["unready_decisions"]
    assert all(names == ["trend"] for _, names in e["unready"])  # pivot structure, not an indicator


def test_a_non_finite_score_is_ineligible(cfg, monkeypatch):
    real = sel.run_period

    def inf(*a, **k):
        p = real(*a, **k)
        return dataclasses.replace(p, metrics=dataclasses.replace(p.metrics, sharpe=float("inf")))

    monkeypatch.setattr(sel, "run_period", inf)
    r = sel.evaluate_walkforward(build(BARS), WINDOWS, rule(train_metric="sharpe"), strategy=S, candidates=[TRADER],
                                 market=mkt(), cfg=cfg, initial_cash=D(10_000), policy=POL)
    assert r.folds[0].train[0].code == "metric_unavailable" and r.folds[0].selected is None


def test_test_bars_change_no_earlier_choice(cfg):
    crash = BARS[:36] + [ohlc(36 + k, "109", "109", "1", "2") for k in range(12)]
    a, b = make(cfg, bars=BARS).data()["folds"][0], make(cfg, bars=crash).data()["folds"][0]
    for key in ("train", "train_ranking", "validation", "validation_ranking", "selected", "tie_broken"):
        assert a[key] == b[key]
    assert a["test"] != b["test"]


def test_identity_tampering_and_serialization(cfg):
    a = make(cfg)
    assert make(cfg, (IDLE, TRADER), created=T0 + H).fingerprint == a.fingerprint
    assert wfr.WalkForwardRecord.from_json(a.to_json()) == a
    with decimal.localcontext() as c:
        c.prec = 3
        assert make(cfg).content == a.content
    with pytest.raises(RecordError):
        dataclasses.replace(a, content=a.content.replace('"unused_trailing":0', '"unused_trailing":1'))
    dropped, repeated, emptied, extra, old = (a.data() for _ in range(5))
    del dropped["folds"][0]
    repeated["folds"].append(repeated["folds"][1])
    emptied["folds"] = []
    del extra["folds"][0]["test"]
    old["versions"]["record"] = 0
    for d in (dropped, repeated, emptied, extra, old):
        with pytest.raises(RecordError):
            rehash(d)
    spaced = json.dumps(a.data(), sort_keys=True)
    with pytest.raises(RecordError):
        wfr.WalkForwardRecord(spaced, _digest(spaced), T0)


def test_an_incomplete_data_flag_unverifies(cfg):
    d = make(cfg).data()
    d["folds"][1]["validation"][0]["period"]["run"]["complete"] = False
    r = rehash(d)
    assert not r.data_complete and not r.verified


def test_unknown_sections_and_blocked_accounting_are_caught(cfg):
    extra = make(cfg).data() | {"note": "profitable"}
    with pytest.raises(RecordError):
        rehash(extra)
    d = make(cfg).data()
    d["folds"][0]["train"][0]["period"]["run"]["integrity_blocked"] = True  # the code still says eligible
    r = rehash(d)
    assert not r.accounting_ok and r.folds_complete and not r.verified


def test_a_refused_configuration_is_not_counted_as_missing_history(cfg):
    from tests.test_strategies_trend import cfg as tcfg
    from tradeplat.backtest.adapter import make_decider
    from tradeplat.backtest.runner import run_backtest

    ex = PaperExchange(cfg, D(10_000), T0, POL)
    decider = make_decider(S, tcfg(require_higher_timeframe=True), mkt(), ex, cfg)
    run_backtest(build(BARS), ex, decider)
    assert decider.unready == [] and decider.diagnostics


@pytest.mark.parametrize("code", [sel.ERROR, sel.NOT_VERIFIED, sel.WARMUP, sel.UNREADY, sel.FEW_TRADES])
def test_only_an_incomplete_test_run_unverifies_a_fold(cfg, code):
    d = make(cfg).data()
    d["folds"][1]["test"]["code"] = code
    assert rehash(d).verified is (code == sel.FEW_TRADES)
