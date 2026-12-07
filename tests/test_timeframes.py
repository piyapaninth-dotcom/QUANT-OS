from datetime import UTC, datetime

import pytest

from tradeplat.core.timeframes import MONDAY_ANCHOR_MS, Timeframe


def ms(y, mo, d, h=0, mi=0, s=0, milli=0):
    return int(datetime(y, mo, d, h, mi, s, tzinfo=UTC).timestamp()) * 1000 + milli


def test_exactly_the_eight_supported_timeframes():
    assert [t.value for t in Timeframe] == ["1m", "5m", "15m", "30m", "1h", "4h", "1d", "1w"]


def test_durations():
    assert [t.duration_ms // 60_000 for t in Timeframe] == [1, 5, 15, 30, 60, 240, 1440, 10080]


@pytest.mark.parametrize("bad", ["3m", "2h", "1M", "7m", ""])
def test_unknown_timeframe_rejected(bad):
    with pytest.raises(ValueError):
        Timeframe(bad)


def test_week_anchor_is_a_monday():
    assert datetime.fromtimestamp(MONDAY_ANCHOR_MS / 1000, UTC) == datetime(1970, 1, 5, tzinfo=UTC)
    assert datetime(1970, 1, 5, tzinfo=UTC).weekday() == 0  # 0 = Monday


def test_weekly_candles_start_on_monday_only():
    monday = datetime(2026, 12, 7, tzinfo=UTC)
    assert monday.weekday() == 0
    assert Timeframe.W1.is_aligned(ms(2026, 12, 7))
    assert not Timeframe.W1.is_aligned(ms(2026, 12, 6))  # Sunday
    assert not Timeframe.W1.is_aligned(ms(2026, 12, 8))  # Tuesday
    assert not Timeframe.W1.is_aligned(0)  # the epoch was a Thursday
    assert Timeframe.D1.is_aligned(0)


def test_daily_and_intraday_alignment():
    assert Timeframe.D1.is_aligned(ms(2026, 12, 7))
    assert not Timeframe.D1.is_aligned(ms(2026, 12, 7, 0, 0, 0, 1))
    assert Timeframe.H4.is_aligned(ms(2026, 12, 7, 4))
    assert not Timeframe.H4.is_aligned(ms(2026, 12, 7, 5))
    assert Timeframe.M30.is_aligned(ms(2026, 12, 7, 12, 30))
    assert not Timeframe.M30.is_aligned(ms(2026, 12, 7, 12, 15))


def test_negative_times_are_never_aligned():
    assert not any(t.is_aligned(-t.duration_ms) for t in Timeframe)


def test_floor_finds_the_containing_candle():
    assert Timeframe.W1.floor(ms(2026, 12, 13, 23, 59, 59, 999)) == ms(2026, 12, 7)  # Sunday night -> that Monday
    assert Timeframe.W1.floor(ms(2026, 12, 14)) == ms(2026, 12, 14)  # Monday 00:00 starts a new week
    assert Timeframe.D1.floor(ms(2026, 12, 7, 23, 59, 59, 999)) == ms(2026, 12, 7)
    assert Timeframe.H4.floor(ms(2026, 12, 7, 7, 59)) == ms(2026, 12, 7, 4)
    assert Timeframe.M5.floor(ms(2026, 12, 7, 12, 4, 59, 999)) == ms(2026, 12, 7, 12)


def test_floor_result_is_always_aligned():
    for t in Timeframe:
        for probe in (ms(2026, 1, 1, 13, 37, 21, 5), ms(2028, 2, 29, 23, 59), ms(2027, 1, 1)):
            assert t.is_aligned(t.floor(probe))


# --- epoch boundary (pre-epoch data is unsupported; this documents what happens at the edge) ---

def test_epoch_is_aligned_for_everything_except_weeks():
    assert all(t.is_aligned(0) for t in Timeframe if t is not Timeframe.W1)
    assert not Timeframe.W1.is_aligned(0)  # the epoch was a Thursday
    assert Timeframe.W1.is_aligned(MONDAY_ANCHOR_MS)  # the first weekly candle opens Monday 1970-01-05


def test_floor_at_the_epoch():
    assert all(t.floor(0) == 0 for t in Timeframe if t is not Timeframe.W1)
    assert Timeframe.D1.floor(86_399_999) == 0 and Timeframe.D1.floor(86_400_000) == 86_400_000


def test_before_the_first_candle_floor_is_negative_and_never_aligned():
    assert Timeframe.W1.floor(0) < 0  # 1970-01-01 belongs to a week that started before the epoch
    assert Timeframe.W1.floor(MONDAY_ANCHOR_MS - 1) == MONDAY_ANCHOR_MS - Timeframe.W1.duration_ms
    assert Timeframe.W1.floor(MONDAY_ANCHOR_MS) == MONDAY_ANCHOR_MS
    assert not Timeframe.W1.is_aligned(Timeframe.W1.floor(0))
    assert not any(t.is_aligned(-1) for t in Timeframe)
