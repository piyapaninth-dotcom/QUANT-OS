"""Canonical bar identity, conflict detection, ordering and timeframe binding inside PaperExchange (M5-G2-C-B)."""
from dataclasses import replace
from datetime import timedelta, timezone
from decimal import Decimal as D

import pytest

import tradeplat.paper.exchange as mod
from tests.conftest import NOW
from tests.test_paper_numeric import _bar, _setup
from tests.test_paper_regression import ENTRY_BAR, STOP_GAP, _FailingMarks, _state
from tradeplat.core.timeframes import Timeframe
from tradeplat.paper.bars import BarConflictError, BarError, BarOrderError
from tradeplat.paper.events import EventType
from tradeplat.paper.fills import Bar
from tradeplat.paper.numeric import NumericError, NumericPolicy

PLUS7 = timezone(timedelta(hours=7))


def shifted(b):
    """The same instants written in +07:00."""
    return replace(b, open_time=b.open_time.astimezone(PLUS7), close_time=b.close_time.astimezone(PLUS7))


def registry(ex):
    return (dict(ex._bars), dict(ex._checkpoint), dict(ex._bound_timeframe), dict(ex._marks))


def everything(ex):
    return (_state(ex), registry(ex), [dict(vars(f)) for f in ex.fills], dict(ex._fill_budgets))


def test_a_utc_bar_keeps_the_fill_id_it_always_had(cfg):
    ex, order = _setup(cfg)
    [fill] = ex.on_bar(_bar(0, *ENTRY_BAR))
    assert fill.fill_id == f"{order.order_id}:BTCUSDT:1h:{NOW.isoformat()}" and NOW.isoformat().endswith("+00:00")


def test_the_same_bar_in_another_offset_is_a_replay_not_a_second_fill(cfg):
    ex, _ = _setup(cfg)
    utc = _bar(0, *ENTRY_BAR)
    [fill] = ex.on_bar(utc)
    before = everything(ex)
    assert ex.on_bar(shifted(utc)) == [] and everything(ex) == before  # no fill, ledger entry, event or budget
    ex2, _ = _setup(cfg)  # and the other way round: the first copy may be the offset one
    [fill2] = ex2.on_bar(shifted(utc))
    assert fill2.fill_id == fill.fill_id and ex2.on_bar(utc) == [] and len(ex2.fills) == 1
    assert ex2.reconcile() == []


def test_a_replay_with_numerically_equal_decimals_is_still_a_replay(cfg):
    ex, _ = _setup(cfg)
    utc = _bar(0, *ENTRY_BAR)
    ex.on_bar(utc)
    again = replace(utc, open=utc.open * D("1.00"), volume=D("100.000"))
    assert again.volume == utc.volume and ex.on_bar(again) == [] and len(ex.fills) == 1


def test_a_conflicting_replay_is_refused_and_changes_nothing(cfg):
    ex, _ = _setup(cfg)
    utc = _bar(0, *ENTRY_BAR)
    ex.on_bar(utc)
    before = everything(ex)
    for other in (replace(utc, volume=D("101")), shifted(replace(utc, close=D("100900")))):
        with pytest.raises(BarConflictError) as err:
            ex.on_bar(other)
        assert "101" not in str(err.value) and everything(ex) == before


def test_older_known_bars_replay_or_conflict_and_older_unknown_bars_are_refused(cfg):
    ex, _ = _setup(cfg)
    first, third = _bar(0, *ENTRY_BAR), _bar(2, "100800", "101000", "100000", "100800")
    ex.on_bar(first)
    ex.on_bar(third)  # a skipped hour is not this slice's business (G2-D)
    before = everything(ex)
    assert ex.on_bar(first) == [] and everything(ex) == before  # older, known, identical: legitimate replay
    with pytest.raises(BarConflictError):
        ex.on_bar(replace(first, volume=D("1")))  # older, known, different
    with pytest.raises(BarOrderError):
        ex.on_bar(_bar(1, "100800", "101000", "100000", "100800"))  # older and never seen
    assert everything(ex) == before and ex._marks["BTCUSDT"] == D("100800")  # the old bar did not move the mark


def test_streams_are_independent_per_symbol(cfg):
    ex, _ = _setup(cfg)
    ex.on_bar(_bar(5, *ENTRY_BAR))
    t = NOW  # ETH at an EARLIER time than BTC's checkpoint: a different stream, so fine
    ex.on_bar(Bar("ETHUSDT", "1h", t, t + timedelta(hours=1), D(3000), D(3010), D(2990), D(3000), D(10), True))
    assert set(ex._bound_timeframe) == {"BTCUSDT", "ETHUSDT"} and len(ex._checkpoint) == 2


def test_a_symbol_is_bound_to_one_timeframe(cfg):
    ex, _ = _setup(cfg)
    ex.on_bar(_bar(0, *ENTRY_BAR))
    before = everything(ex)
    h4 = Bar("BTCUSDT", "4h", NOW + timedelta(hours=8), NOW + timedelta(hours=12), D(100), D(110), D(90), D(105),
             D(10), True)
    with pytest.raises(BarOrderError):
        ex.on_bar(h4)
    assert everything(ex) == before and ex._bound_timeframe == {"BTCUSDT": "1h"}


def test_a_zero_volume_first_bar_binds_and_checkpoints_without_a_fill(cfg):
    ex, _ = _setup(cfg)
    b = _bar(0, "100500", "101000", "99900", "100800", v="0")
    assert ex.on_bar(b) == [] and ex._bound_timeframe == {"BTCUSDT": "1h"}
    assert ex._checkpoint == {("BTCUSDT", "1h"): b.open_time} and len(ex._bars) == 1


@pytest.mark.parametrize("change", [dict(high=D("1")), dict(timeframe="2h"), dict(volume=D("-1")),
                                    dict(open_time=NOW.replace(tzinfo=None))])
def test_an_invalid_bar_is_refused_before_anything_exists(cfg, change):
    ex, _ = _setup(cfg)
    before = everything(ex)
    with pytest.raises(BarError):
        ex.on_bar(replace(_bar(0, *ENTRY_BAR), **change))
    assert everything(ex) == before and ex._bars == {} and ex._bound_timeframe == {} and ex._checkpoint == {}


def test_the_open_candle_refusal_still_comes_first(cfg):
    ex, _ = _setup(cfg)
    with pytest.raises(ValueError, match="open candle"):
        ex.on_bar(replace(_bar(0, *ENTRY_BAR), closed=False))


def test_a_failed_first_bar_publishes_nothing_and_the_retry_applies_once(cfg, monkeypatch):
    ex, _ = _setup(cfg)
    before = everything(ex)
    monkeypatch.setattr(ex, "_marks", _FailingMarks(ex._marks))  # fails AFTER the three registry writes
    bar = _bar(0, *ENTRY_BAR)
    with pytest.raises(RuntimeError, match="injected"):
        ex.on_bar(bar)
    assert registry(ex)[:3] == ({}, {}, {}) and not ex.fills
    monkeypatch.undo()
    assert everything(ex) == before
    assert len(ex.on_bar(bar)) == 1 and ex.on_bar(bar) == [] and len(ex.fills) == 1


def test_a_failed_newer_bar_puts_back_the_previous_checkpoint_not_nothing(cfg, monkeypatch):
    ex, _ = _setup(cfg)
    a, b = _bar(0, *ENTRY_BAR), _bar(1, "100800", "101000", "100000", "100900")
    ex.on_bar(a)
    before = everything(ex)
    monkeypatch.setattr(ex, "_marks", _FailingMarks(ex._marks))
    with pytest.raises(RuntimeError):
        ex.on_bar(b)
    monkeypatch.undo()
    assert ex._checkpoint == {("BTCUSDT", "1h"): a.open_time} and b.key not in ex._bars
    assert ex._bound_timeframe == {"BTCUSDT": "1h"} and ex._marks["BTCUSDT"] == a.close  # the old mark survives
    assert everything(ex) == before
    ex.on_bar(b)
    ex.on_bar(b)
    assert ex._checkpoint == {("BTCUSDT", "1h"): b.open_time} and ex.reconcile() == []


def test_a_numeric_failure_on_an_offset_bar_uses_the_canonical_key_and_commits_nothing(cfg, monkeypatch):
    ex, order = _setup(cfg)
    utc = _bar(0, *ENTRY_BAR)
    monkeypatch.setattr(mod, "Fill", lambda *a, **k: (_ for _ in ()).throw(NumericError("123.45 secret")))
    with pytest.raises(NumericError, match="secret"):  # the original error, unchanged
        ex.on_bar(shifted(utc))
    [cancelled, numeric] = ex.risk_events
    assert numeric.kind is EventType.NUMERIC_HALT and numeric.trade_id == numeric.bar_key == utc.key
    assert cancelled.bar_key == utc.key and utc.key not in ex._bars and registry(ex)[:3] == ({}, {}, {})
    assert ex.halted and not ex.fills
    monkeypatch.undo()
    assert ex.on_bar(shifted(utc)) == [] and order.status.value == "CANCELED"  # accepted again, nothing to buy


def test_events_failures_and_stop_gap_use_the_canonical_key_for_offset_bars(cfg):
    ex, _ = _setup(cfg)
    ex.on_bar(shifted(_bar(0, *ENTRY_BAR)))
    stop = _bar(1, *STOP_GAP)
    del ex.ledger._by_id[ex.fills[0].fill_id]  # the entry lost its ledger entry: the stop report fails
    ex.on_bar(shifted(stop))
    [failure] = ex.reporting_failures
    assert failure.kind == "accounting_integrity" and failure.bar_key == stop.key
    assert ex.fills[-1].fill_id.endswith(stop.key)
    assert stop.key.endswith("+00:00") and "+07:00" not in repr(ex.fills) + repr(ex.reporting_failures)


def test_stop_gap_and_refusal_events_carry_the_canonical_key(cfg):
    ex, _ = _setup(cfg)
    ex.on_bar(shifted(_bar(0, *ENTRY_BAR)))
    stop = _bar(1, *STOP_GAP)
    ex.on_bar(shifted(stop))
    [event] = ex.risk_events
    assert event.kind is EventType.STOP_GAP_LOSS and event.bar_key == stop.key
    ex2, o = _setup(cfg)
    o.kind, o.price = mod.OrderType.MARKET, None
    refused = _bar(0, "108000", "109000", "107000", "108500")
    ex2.on_bar(shifted(refused))
    assert [(e.kind, e.bar_key) for e in ex2.risk_events] == [(EventType.ENTRY_REFUSED_AT_FILL, refused.key)]


def test_the_callers_bar_is_never_changed(cfg):
    ex, _ = _setup(cfg)
    b = shifted(_bar(0, *ENTRY_BAR))
    before = repr(b)
    ex.on_bar(b)
    assert repr(b) == before and b.open_time.utcoffset() == timedelta(hours=7)


def test_a_timeframe_enum_member_works_as_the_timeframe(cfg):
    ex, _ = _setup(cfg)
    ex.on_bar(replace(_bar(0, *ENTRY_BAR), timeframe=Timeframe.H1))
    assert ex._bound_timeframe == {"BTCUSDT": "1h"} and next(iter(ex._bars)).startswith("BTCUSDT:1h:")


def test_a_refused_numeric_boundary_still_halts_as_before(cfg):
    tiny = NumericPolicy(D("1e-8"), D("1e9"), D("100"), D("1e12"))
    ex, _ = _setup(cfg, tiny)
    with pytest.raises(NumericError):
        ex.on_bar(_bar(0, *ENTRY_BAR))
    assert ex.halted and ex._bars == {}


class _FailingTable(dict):
    def __setitem__(self, k, v):
        raise RuntimeError("injected")


@pytest.mark.parametrize("table", ["_bars", "_checkpoint", "_bound_timeframe"])
def test_a_failure_in_any_publication_write_undoes_the_writes_before_it(cfg, monkeypatch, table):
    ex, _ = _setup(cfg)
    a, b = _bar(0, *ENTRY_BAR), _bar(1, "100800", "101000", "100000", "100900")
    ex.on_bar(a)
    before = everything(ex)
    monkeypatch.setattr(ex, table, _FailingTable(getattr(ex, table)))
    with pytest.raises(RuntimeError, match="injected"):
        ex.on_bar(b)
    monkeypatch.undo()
    assert everything(ex) == before and ex._marks["BTCUSDT"] == a.close  # marks, key, checkpoint, binding as before
    assert len(ex.on_bar(b)) == 0 and b.key in ex._bars and ex._marks["BTCUSDT"] == b.close
