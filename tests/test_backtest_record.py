"""M6-S6 run record tests. FIXTURES ARE HAND-WRITTEN AND SYNTHETIC: not market data, no performance meaning."""
import dataclasses
import decimal
import json
from datetime import timedelta
from decimal import Decimal as D

import pytest

from tests.test_backtest_adapter import CONFIG, mkt
from tests.test_backtest_dataset import T0, H, build
from tests.test_backtest_split import TWICE
from tests.test_paper_numeric import POL
from tests.test_strategies_trend import S
from tradeplat.backtest.record import BacktestRunRecord, RecordError, _digest, record_split_run
from tradeplat.backtest.split import make_split
from tradeplat.paper.exchange import PaperExchange


def make(cfg, *, created=T0, bars=TWICE, **kw):
    ds = build(bars)
    args = dict(strategy=S, config=CONFIG, market=mkt(), cfg=cfg, initial_cash=D(10_000), policy=POL) | kw
    return record_split_run(ds, make_split(ds, T0 + 12 * H, 0), created_at=created, **args)


def rehash(d):
    content = json.dumps(d, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return BacktestRunRecord(content, _digest(content), T0)


def test_identical_runs_give_one_identity_whatever_the_creation_time(cfg):
    a, b = make(cfg), make(cfg, created=T0 + H)
    assert (a.fingerprint, a.run_id, a.content) == (b.fingerprint, b.run_id, b.content) and a != b
    assert a.verified and a.accounting_ok and a.data_complete and a.metrics_available


def test_every_input_changes_the_fingerprint(cfg):
    base = make(cfg).fingerprint
    changed = [make(cfg, initial_cash=D(20_000)), make(cfg, settle_margin=timedelta(seconds=30)),
               make(cfg, market=dataclasses.replace(mkt(), spread_bps=D(2))),
               make(cfg, market=mkt(min_notional=D(11)))]
    assert len({base, *(r.fingerprint for r in changed)}) == 5


def test_the_record_keeps_the_periods_apart_with_their_counts_and_assumptions(cfg):
    d = make(cfg).data()
    assert d["assumptions"]["assumed_spread_bps"] == {"d": "1"} and d["random_seed"] is None
    assert d["split"]["warmup_bars"] == 0 and d["dataset"]["bar_count"] == 24
    for p in ("in_sample", "out_of_sample"):
        assert d[p]["completed_trades"] == 1 and len(d[p]["run"]["equity"]) == 13 and not d[p]["open_position"]
    assert d["in_sample"]["dataset_fingerprint"] != d["out_of_sample"]["dataset_fingerprint"]


def test_it_is_immutable_and_survives_serialization(cfg):
    a = make(cfg)
    with pytest.raises(dataclasses.FrozenInstanceError):
        a.content = "{}"  # type: ignore[misc]
    a.data()["in_sample"]["trade_pnl"].clear()  # a copy
    assert a.data()["in_sample"]["trade_pnl"] and BacktestRunRecord.from_json(a.to_json()) == a


def test_tampering_and_malformed_records_are_refused(cfg):
    a = make(cfg)
    with pytest.raises(RecordError):
        dataclasses.replace(a, content=a.content.replace('"completed_trades":1', '"completed_trades":2'))
    missing, extra, short, old = a.data(), a.data(), a.data(), a.data()
    del missing["out_of_sample"]
    extra["note"] = "profitable"
    del short["in_sample"]["run"]["reconcile_issues"]
    old["versions"]["record"] = 0
    for d in (missing, extra, short, old, []):
        with pytest.raises(RecordError):
            rehash(d)
    spaced = json.dumps(a.data(), sort_keys=True)  # same data, not the canonical text
    with pytest.raises(RecordError):
        BacktestRunRecord(spaced, _digest(spaced), T0)
    no_content = '{"content": 1, "fingerprint": "x", "created_at": "2026-01-01T00:00:00+00:00"}'
    for text in ("nonsense", "{}", "[]", no_content):
        with pytest.raises(RecordError):
            BacktestRunRecord.from_json(text)
    with pytest.raises(ValueError):
        make(cfg, created=T0.replace(tzinfo=None))


def test_failed_or_incomplete_runs_are_never_verified(cfg, monkeypatch):
    for key, value, flag in [("complete", False, "data_complete"), ("integrity_blocked", True, "accounting_ok")]:
        d = make(cfg).data()
        d["out_of_sample"]["run"][key] = value
        r = rehash(d)
        assert not r.verified and not getattr(r, flag)
    monkeypatch.setattr(PaperExchange, "reconcile", lambda self: ["positions: mismatch"])
    r = make(cfg)
    assert not r.verified and not r.accounting_ok and r.data_complete and not r.metrics_available


def test_the_ambient_decimal_context_changes_nothing(cfg):
    base = make(cfg).fingerprint
    with decimal.localcontext() as c:
        c.prec, c.rounding = 3, decimal.ROUND_UP
        assert make(cfg).fingerprint == base


def test_the_assumptions_record_the_values_actually_used(cfg):
    a = make(cfg, settle_margin=timedelta(seconds=30)).data()["assumptions"]
    assert a["initial_cash"] == {"d": "10000"} and a["settle_margin_us"] == 30_000_000
    assert a["risk_config_sha256"] == cfg.sha256 and a["policy_fingerprint"] == POL.fingerprint


def test_versions_are_explicit_and_the_calmar_flag_survives_serialization(cfg):
    a = BacktestRunRecord.from_json(make(cfg).to_json()).data()
    assert a["versions"] == {"record": 2, "dataset": 1, "split": 1, "runner": 2, "metrics": 3, "adapter": 1}
    assert a["in_sample"]["metrics"]["calmar_overflow"] is False


def test_a_split_run_that_could_never_decide_says_so(cfg):
    from tests.test_backtest_adapter import ohlc

    d = make(cfg, bars=[ohlc(k, "100", "100", "100", "100") for k in range(24)]).data()  # no pivots ever form
    assert d["in_sample"]["unready_decisions"] == 12 and d["out_of_sample"]["unready_decisions"] == 12
    assert "trend" in d["in_sample"]["unready"][0][1]


def test_the_run_identity_does_not_depend_on_how_a_price_is_written(cfg):
    from tests.test_backtest_adapter import ohlc

    plain = make(cfg, bars=[ohlc(k, "100", "100", "100", "100") for k in range(24)])
    padded = make(cfg, bars=[ohlc(k, "100.0000", "100.0000", "100.0000", "100.0000") for k in range(24)])
    assert plain.fingerprint == padded.fingerprint
