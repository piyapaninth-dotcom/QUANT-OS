"""M6-S8-D sensitivity record tests. Synthetic fixtures only (see test_backtest_sensitivity); no performance meaning."""
import decimal
import json
from datetime import UTC, datetime
from decimal import Decimal as D

import pytest

from tests.test_backtest_adapter import mkt, ohlc
from tests.test_backtest_dataset import build
from tests.test_backtest_selection import BARS, TRADER, WINDOWS
from tests.test_paper_numeric import POL
from tests.test_strategies_trend import S
from tradeplat.backtest import sensitivity_grid as sg
from tradeplat.backtest import sensitivity_record as sr
from tradeplat.backtest.record import RecordError, _digest
from tradeplat.paper.exchange import PaperExchange

NOW = datetime(2026, 1, 1, tzinfo=UTC)
FULL = {"rsi_lower": [50.0, 94.0], "rsi_upper": [95.0, 96.0]}


def record(cfg, parameters=None, mode=sg.FULL_GRID, bars=BARS, now=NOW):
    grid = sg.SensitivityGridConfig.of(TRADER, parameters or FULL, mode, 50)
    return sr.record_sensitivity(build(bars), WINDOWS, grid, strategy=S, market=mkt(), cfg=cfg,
                                 initial_cash=D(10_000), policy=POL, created_at=now)


def forged(r, change):
    d = r.data()
    change(d)
    content = json.dumps(d, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return sr.SensitivityRecord(content, _digest(content), NOW)


def test_a_record_keeps_everything_and_reloads(cfg):
    r = record(cfg, {"rsi_lower": [50.0, 94.0], "ema_fast": [3, 9]})  # ema_fast=9 is refused
    d = r.data()
    assert [c["code"] for c in d["configs"]].count("invalid_config") == 2 and d["grid"]["unique"] == len(d["configs"])
    assert len(d["evaluations"]) == 2 * sum(c["code"] == "valid" for c in d["configs"])
    assert {e["segment"] for e in d["evaluations"]} == {"train", "validation"} == set(d["folds"][0]["segments"])
    assert d["warning"] == sr.WARNING and d["versions"]["sensitivity"] == 1
    assert r.verified and r.all_runs_completed and r.metrics_available
    assert sr.SensitivityRecord.from_json(r.to_json()) == r


def test_summary_by_hand(cfg):
    d = record(cfg).data()
    by = {json.dumps(c["config"]["rsi_lower"]): c["fingerprint"] for c in d["configs"]}
    idle = d["summary"]["configs"][by[json.dumps({"f": "94.0"})]]["train"]
    assert idle["runs"] == 1 and idle["codes"] == {"eligible": 1} and idle["trades"]["median"] == {"d": "0"}
    assert idle["trades_vs_base"]["min"] == {"d": "-1"} and idle["net_return_sign_differs_from_base"] == 1
    assert idle["net_return"]["observations"] == 1 and idle["net_return"]["excluded"] == 0
    term = d["summary"]["interactions"][0]
    assert term["observations"] == 1 and term["median"] == {"d": "0"}


def test_stats_are_exact_and_null_when_empty():
    with decimal.localcontext() as c:
        c.prec = 2
        s = sr._stats([D("1.0000000001"), None, D("3.0000000002"), D("2"), D("9")])
    assert (s["observations"], s["excluded"]) == (4, 1)
    assert (s["min"], s["median"], s["max"]) == (D("1.0000000001"), D("2.5000000001"), D(9))
    assert sr._stats([None]) == {"observations": 0, "excluded": 1, "min": None, "median": None, "max": None}


def test_a_failed_variant_is_kept_without_unverifying_but_a_failed_base_does(cfg, monkeypatch):
    r = record(cfg, {"ema_slow": [40]}, sg.ONE_AT_A_TIME)  # cannot warm up
    assert r.verified and not r.all_runs_completed and not r.metrics_available
    d = r.data()
    bad = d["summary"]["configs"][d["configs"][1]["fingerprint"]]["validation"]
    assert bad["codes"] == {"insufficient_warmup": 1} and bad["net_return"] == {
        "observations": 0, "excluded": 1, "min": None, "median": None, "max": None}

    def code(d):
        d["evaluations"][0]["run"]["code"] = "error"

    assert not forged(r, code).verified
    monkeypatch.setattr(PaperExchange, "reconcile", lambda self: ["positions: mismatch"])
    broken = record(cfg)
    assert not broken.accounting_ok and not broken.verified


def test_missing_repeated_or_edited_parts_are_refused(cfg):
    r = record(cfg)
    assert r.data()["interactions"]
    for change in (lambda d: d["evaluations"].pop(), lambda d: d["evaluations"].append(d["evaluations"][-1]),
                   lambda d: d["interactions"].pop(), lambda d: d["configs"].pop(),
                   lambda d: d["folds"].append(d["folds"][0]), lambda d: d["folds"].clear(),
                   lambda d: d["folds"][0]["segments"].update(test={}), lambda d: d.update(warning=""),
                   lambda d: d.update(extra=1), lambda d: d["versions"].update(record=2),
                   lambda d: d["grid"].update(requested=1), lambda d: d["summary"]["configs"].clear()):
        with pytest.raises(RecordError):
            forged(r, change)
    with pytest.raises(RecordError):
        sr.SensitivityRecord(r.content.replace("BTCUSDT", "ETHUSDT"), r.fingerprint, NOW)
    with pytest.raises(RecordError):
        sr.SensitivityRecord(r.content + " ", _digest(r.content + " "), NOW)


def test_repeatable_and_independent_of_future_bars(cfg):
    r = record(cfg)
    with decimal.localcontext() as c:
        c.prec = 3
        again = record(cfg, now=datetime(2026, 2, 1, tzinfo=UTC))
    assert (again.content, again.fingerprint, again.run_id) == (r.content, r.fingerprint, r.run_id)
    other = record(cfg, bars=BARS[:36] + [ohlc(36 + k, "109", "109", "1", "2") for k in range(12)]).data()
    mine = r.data()
    assert other.pop("dataset") != mine.pop("dataset") and other == mine


def test_one_at_a_time_with_two_parameters_has_no_interaction_terms(cfg):
    d = record(cfg, mode=sg.ONE_AT_A_TIME).data()
    assert d["interaction_terms"] == [] == d["interactions"] and len(d["configs"]) > 2


def test_each_structural_check_stands_on_its_own(cfg):
    r = record(cfg, {"ema_fast": [9]}, sg.ONE_AT_A_TIME)  # base plus one refused configuration

    def duplicate(d):
        d["configs"].append(d["configs"][1])
        d["grid"].update(unique=3, requested=3)

    def empty(d):
        d["folds"].clear()
        d["evaluations"].clear()

    for change in (duplicate, empty, lambda d: d["grid"].update(unique=9), lambda d: d["folds"][0].update(index=1)):
        with pytest.raises(RecordError):
            forged(r, change)
