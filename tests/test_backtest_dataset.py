"""M6-S1 tests. FIXTURES ARE HAND-WRITTEN AND SYNTHETIC: not market data, no performance meaning."""
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal as D
from decimal import localcontext

import pytest

from tradeplat.backtest.clock import ClockError, HistoricalClock
from tradeplat.backtest.dataset import DatasetError, DatasetSnapshot
from tradeplat.backtest.events import GENESIS_ID, EventLog
from tradeplat.paper.bars import BarError
from tradeplat.paper.fills import Bar

T0 = datetime(2026, 1, 1, tzinfo=UTC)
H = timedelta(hours=1)


def bar(i: int, sym: str = "BTCUSDT", close: str = "101.5", **kw: object) -> Bar:
    o = T0 + i * H
    f = dict(symbol=sym, timeframe="1h", open_time=o, close_time=o + H, open=D(100), high=D(105), low=D(99),
             close=D(close), volume=D(10), closed=True)
    f.update(kw)
    return Bar(**f)  # type: ignore[arg-type]


def build(bars: list[Bar], **kw: object) -> DatasetSnapshot:
    return DatasetSnapshot.build(bars, source="unit-test", label="hand-written fixture", **kw)  # type: ignore[arg-type]


def test_fingerprint_is_stable_and_order_independent():
    a = build([bar(0), bar(1), bar(2)])
    assert a.fingerprint == build([bar(2), bar(0), bar(1)]).fingerprint
    assert a.fingerprint != build([bar(0), bar(1), bar(2, close="102")]).fingerprint
    assert len(a.fingerprint) == 64 and len(a) == 3


def test_fingerprint_ignores_decimal_context_and_trailing_zeros():
    base = build([bar(0, close="101.50")])
    for prec in (3, 60):
        with localcontext() as c:
            c.prec = prec
            assert build([bar(0, close="101.5")]).fingerprint == base.fingerprint


def test_timezone_equivalence():
    plus7 = timezone(timedelta(hours=7))
    b = bar(0)
    other = replace(b, open_time=b.open_time.astimezone(plus7), close_time=b.close_time.astimezone(plus7))
    snap = build([other])
    assert snap.fingerprint == build([b]).fingerprint
    assert next(snap.batches())[0].open_time.utcoffset() == timedelta(0)


@pytest.mark.parametrize("make", [
    lambda: bar(0, open_time=datetime(2026, 1, 1), close_time=datetime(2026, 1, 1, 1)),  # naive
    lambda: bar(0, closed=False),  # incomplete candle
    lambda: bar(0, high=D(98)),  # inconsistent prices
])
def test_invalid_bars_refused(make):
    with pytest.raises(BarError):
        build([make()])


def test_duplicate_and_conflicting_bars_refused():
    with pytest.raises(DatasetError, match="duplicate"):
        build([bar(0), bar(0)])
    with pytest.raises(DatasetError, match="conflicting"):
        build([bar(0), bar(0, close="102")])


def test_missing_interval_refused_by_default_and_reported_when_allowed():
    with pytest.raises(DatasetError, match="1 missing-bar gap"):
        build([bar(0), bar(1), bar(3)])
    snap = build([bar(0), bar(1), bar(3)], allow_gaps=True)
    (gap,) = snap.gaps
    assert gap.missing_intervals == 1 and gap.first_missing_open == T0 + 2 * H
    assert len(list(snap.batches())) == 3  # nothing interpolated


def test_off_grid_mixed_timeframe_and_empty_refused():
    off = T0 + timedelta(minutes=30)
    with pytest.raises(DatasetError, match="grid"):
        build([bar(0, open_time=off, close_time=off + H)])
    with pytest.raises(DatasetError, match="one timeframe"):
        build([bar(0), bar(1, sym="ETHUSDT", timeframe="4h", open_time=T0, close_time=T0 + 4 * H)])
    with pytest.raises(DatasetError, match="at least one"):
        build([])
    with pytest.raises(DatasetError, match="source"):
        DatasetSnapshot.build([bar(0)], source="", label="x")


def test_timestamp_batches_group_symbols_in_order():
    snap = build([bar(1, "ETHUSDT"), bar(0, "ETHUSDT"), bar(1, "BTCUSDT"), bar(0, "BTCUSDT")])
    got = [[b.symbol for b in batch] for batch in snap.batches()]
    assert got == [["BTCUSDT", "ETHUSDT"], ["BTCUSDT", "ETHUSDT"]]
    closes = [batch[0].close_time for batch in snap.batches()]
    assert closes == sorted(closes)
    assert snap.manifest.symbols == ("BTCUSDT", "ETHUSDT")
    assert snap.manifest.first_open == T0 and snap.manifest.last_close == T0 + 2 * H


def test_snapshot_is_immutable_and_copies_its_input():
    src = [bar(0), bar(1)]
    snap = build(src)
    src.append(bar(2))
    src[0] = bar(0, close="500")
    assert len(snap) == 2 and next(snap.batches())[0].close == D("101.5")
    with pytest.raises(AttributeError):
        snap.fingerprint = "x"  # type: ignore[misc]
    with pytest.raises(AttributeError):
        next(snap.batches())[0].close = D(1)  # type: ignore[misc]


def test_clock_rules():
    c = HistoricalClock(T0)
    assert c.advance_to(T0) == T0
    c.advance_to(T0 + H)
    with pytest.raises(ClockError, match="backwards"):
        c.advance_to(T0)
    with pytest.raises(ClockError, match="aware"):
        c.advance_to(datetime(2027, 1, 1))
    with pytest.raises(ClockError):
        HistoricalClock(datetime(2026, 1, 1))
    assert c.now == T0 + H
    assert c.advance_to(T0 + 2 * H + timedelta(0)).utcoffset() == timedelta(0)
    with pytest.raises(AttributeError):
        c.extra = 1  # type: ignore[attr-defined]  # no stray state


def test_event_log_chain_is_deterministic_and_tamper_evident():
    def run(first_key: str) -> EventLog:
        log = EventLog()
        log.bar_accepted(T0, first_key, "f" * 64)
        log.gap_observed(T0 + H, "g" * 64, 2)
        log.bar_accepted(T0 + H, "k2", "e" * 64)
        return log

    a, b, c = run("k1"), run("k1"), run("other")
    assert [e.seq for e in a.events] == [0, 1, 2]
    assert a.events[0].prev_id == GENESIS_ID and a.events[1].prev_id == a.events[0].event_id
    assert a.head_id == b.head_id != c.head_id
    with pytest.raises(ClockError):
        a.bar_accepted(T0, "late", "d" * 64)  # time went backwards
    with pytest.raises(AttributeError):
        a.events[0].seq = 9  # type: ignore[misc]
