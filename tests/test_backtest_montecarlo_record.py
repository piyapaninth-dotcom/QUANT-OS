"""M6-S9-C record tests. Sources are built from synthetic bars (see test_backtest_selection): no performance meaning.
Each walk-forward test fold has one losing round trip; two folds give the two trades resampling needs."""
import decimal
import json
from datetime import UTC, datetime
from decimal import Decimal as D

import pytest

from tests.test_backtest_adapter import FILL_THEN_STOP, mkt, path
from tests.test_backtest_dataset import build
from tests.test_backtest_selection import BARS, TRADER, WINDOWS, rule
from tests.test_backtest_split import shifted
from tests.test_paper_numeric import POL
from tests.test_strategies_trend import S
from tradeplat.backtest import montecarlo as mc
from tradeplat.backtest import montecarlo_record as mr
from tradeplat.backtest.record import BacktestRunRecord, RecordError, _digest, record_split_run
from tradeplat.backtest.split import make_split
from tradeplat.backtest.walkforward_record import WalkForwardRecord, record_walkforward
from tradeplat.paper.exchange import PaperExchange
from tradeplat.strategies.canonical import canonical_json

NOW = datetime(2026, 1, 1, tzinfo=UTC)
CONFIG = mc.MonteCarloConfig(mc.IID, 7, 50, 100)
LONG = [b for k in range(5) for b in shifted(path(FILL_THEN_STOP), 12 * k)]  # two folds


@pytest.fixture
def walk(cfg):
    return record_walkforward(build(LONG), WINDOWS, rule(), strategy=S, candidates=[TRADER], market=mkt(), cfg=cfg,
                              initial_cash=D(10_000), policy=POL, created_at=NOW)


def forged(record, change, cls):
    d = record.data()
    change(d)
    content = json.dumps(d, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return cls(content, _digest(content), NOW)


def make(source, config=CONFIG, now=NOW):
    return mr.record_montecarlo(source, config, created_at=now)


def test_walkforward_test_trades_are_the_only_input(walk):
    r = make(walk)
    d, source = r.data(), walk.data()
    assert d["source"]["fingerprint"] == walk.fingerprint and d["source"]["kind"] == "walkforward"
    assert d["source"]["dataset"] == source["dataset"] and d["source"]["initial_cash"] == {"d": "10000"}
    assert [f["trade_pnl"] for f in d["folds"]] == [f["test"]["period"]["trade_pnl"] for f in source["folds"]]
    assert [f["first_close"] for f in d["folds"]] == [f["segments"]["test"]["first_close"] for f in source["folds"]]
    assert d["result"]["source_trades"] == len(d["folds"]) == 2 == d["result"]["fold_trades"].__len__()
    pnl = [[D(x["d"]) for x in f["trade_pnl"]] for f in d["folds"]]
    direct = mc.simulate(pnl, D(10_000), walk.fingerprint, CONFIG)
    assert d["result"]["net_return"]["maximum"] == {"d": str(direct.net_return.maximum).rstrip("0")}
    assert d["result"]["observations"] == 50 and d["result"]["loss_paths"] == 50 and d["result"]["ruin_paths"] == 0
    assert r.verified and r.metrics_available and d["label"] == mr.LABEL
    assert mr.MonteCarloRecord.from_json(r.to_json()) == r


def test_repeatable_in_any_context_and_both_methods(walk):
    r = make(walk)
    with decimal.localcontext() as c:
        c.prec = 2
        assert make(walk, now=datetime(2026, 2, 1, tzinfo=UTC)).fingerprint == r.fingerprint
    block = make(walk, mc.MonteCarloConfig(mc.BLOCK, 7, 50, 100, block_length=1))
    assert block.fingerprint != r.fingerprint and block.data()["sampling"]["block_length"] == 1


def test_a_split_record_uses_out_of_sample_only_and_too_few_trades_is_classified(cfg):
    data = build(BARS)
    split = record_split_run(data, make_split(data, BARS[35].close_time, 12), strategy=S, config=TRADER,
                             market=mkt(), cfg=cfg, initial_cash=D(10_000), policy=POL, created_at=NOW)
    d = make(split).data()
    assert d["source"]["kind"] == "split" and len(d["folds"]) == 1
    assert d["folds"][0]["trade_pnl"] == split.data()["out_of_sample"]["trade_pnl"]
    assert d["result"]["status"] == "insufficient_sample" and d["result"]["net_return"] is None
    assert not make(split).metrics_available


def test_unsupported_and_unverified_sources_are_refused(walk, cfg, monkeypatch):
    with pytest.raises(mr.SourceError) as e:
        make(make(walk))
    assert e.value.code == "unsupported_source"
    monkeypatch.setattr(PaperExchange, "reconcile", lambda self: ["positions: mismatch"])
    bad = record_walkforward(build(LONG), WINDOWS, rule(), strategy=S, candidates=[TRADER], market=mkt(), cfg=cfg,
                             initial_cash=D(10_000), policy=POL, created_at=NOW)
    with pytest.raises(mr.SourceError) as e:
        make(bad)
    assert e.value.code == "unverified_source"


def test_overlapping_test_windows_are_refused(walk):
    def overlap(d):
        d["folds"][1]["segments"]["test"]["start"] = d["folds"][0]["segments"]["test"]["stop"] - 1

    with pytest.raises(mr.SourceError) as e:
        make(forged(walk, overlap, WalkForwardRecord))
    assert e.value.code == "overlapping_folds"


def test_edited_records_are_refused(walk):
    r = make(walk)
    for change in (lambda d: d["result"].update(loss_paths=0), lambda d: d["folds"].pop(),
                   lambda d: d["sampling"].update(paths=49), lambda d: d["sampling"].update(paths=101),
                   lambda d: d["source"]["initial_cash"].update(d="1"), lambda d: d.update(label="forecast"),
                   lambda d: d["limitations"].pop(), lambda d: d.update(extra=1),
                   lambda d: d["versions"].update(record=2), lambda d: d["folds"][0]["trade_pnl"][0].update(d="x")):
        with pytest.raises(RecordError):
            forged(r, change, mr.MonteCarloRecord)
    with pytest.raises(RecordError):
        mr.MonteCarloRecord(r.content + " ", _digest(r.content + " "), NOW)
    with pytest.raises(RecordError):
        mr.MonteCarloRecord(r.content, "0" * 64, NOW)
    with pytest.raises(RecordError):
        BacktestRunRecord(r.content, r.fingerprint, NOW)


def test_train_and_validation_trades_cannot_reach_the_result(walk):
    # the fixture repeats one path, so mark the other segments' trades to tell them apart
    def mark(d):
        for f in d["folds"]:
            for e in (*f["train"], *f["validation"]):
                e["period"]["trade_pnl"] = [{"d": "999"}]

    a, b = make(walk).data(), make(forged(walk, mark, WalkForwardRecord)).data()
    assert a["folds"] == b["folds"]


def split_record(cfg, out_of_sample):
    bars = BARS[:12] + shifted(out_of_sample, 12)
    data = build(bars)
    return record_split_run(data, make_split(data, bars[11].close_time, 0), strategy=S, config=TRADER, market=mkt(),
                            cfg=cfg, initial_cash=D(10_000), policy=POL, created_at=NOW)


def refused(record, source, code="source_mismatch"):
    with pytest.raises(mr.SourceError) as e:
        mr.verify_source(record, source)
    assert e.value.code == code


def test_the_original_source_verifies_after_a_reload(walk):
    r = mr.MonteCarloRecord.from_json(make(walk).to_json())
    assert mr.verify_source(r, WalkForwardRecord.from_json(walk.to_json())) is None


def test_trades_that_did_not_come_from_the_named_source_are_refused(walk, cfg):
    def alter(d):
        d["folds"][0]["test"]["period"]["trade_pnl"] = [{"d": "999"}]

    real = make(walk).data()
    fake = make(forged(walk, alter, WalkForwardRecord))  # self-consistent: it loads
    refused(fake, walk)

    def claim(d):  # the altered trades, now naming the real source, with the hash recomputed
        d["source"] = real["source"]
        d["result"] = json.loads(canonical_json(mr._result(d["folds"], "10000", walk.fingerprint, CONFIG)))

    refused(forged(fake, claim, mr.MonteCarloRecord), walk)
    for change in (lambda d: d["folds"][0].update(first_close="2000-01-01T00:00:00+00:00"),
                   lambda d: d["folds"][1].update(config_hash="x"), lambda d: d["source"].update(kind="split")):
        refused(forged(make(walk), change, mr.MonteCarloRecord), walk)
    refused(make(walk), split_record(cfg, path(FILL_THEN_STOP)))
    refused(make(walk), make(walk), "unsupported_source")


def test_an_open_position_at_the_end_is_not_a_trade(cfg):
    held = path(FILL_THEN_STOP[:1] + [("109.5", "110", "108.5", "109.5")] * 3)  # filled, then nothing closes it
    source = split_record(cfg, held)
    out = source.data()["out_of_sample"]
    assert source.verified and out["open_position"] and out["trade_pnl"] == [] and out["completed_trades"] == 0
    r = make(source)
    d = r.data()
    assert d["folds"][0]["open_position"] and d["folds"][0]["trade_count"] == 0
    assert d["result"]["source_trades"] == 0 and d["result"]["status"] == "insufficient_sample"
    mr.verify_source(r, source)
