import pytest

from tests.test_timeframes import ms
from tradeplat.core.timeframes import Timeframe as TF
from tradeplat.market_data.closure import (
    DEFAULT_SETTLE_MS,
    MAX_OFFSET_AGE_MS,
    ClosureState,
    closure_state,
    exchange_now_ms,
    latest_closed_open_ms,
    measure_offset,
    next_candle_due_ms,
)

CLOSED, FORMING, FUTURE = ClosureState.CLOSED, ClosureState.FORMING, ClosureState.FUTURE
S = DEFAULT_SETTLE_MS


def test_daily_candle_around_utc_midnight():
    opened = ms(2026, 12, 6)  # Sunday's candle ends at Monday 00:00
    end = ms(2026, 12, 7)
    assert closure_state(opened, TF.D1, end - 1, S) == FORMING  # 23:59:59.999 is still the same day
    assert closure_state(opened, TF.D1, end, S) == FORMING  # midnight: ended, but not settled
    assert closure_state(opened, TF.D1, end + S - 1, S) == FORMING  # 1 ms before the margin ends
    assert closure_state(opened, TF.D1, end + S, S) == CLOSED


def test_weekly_candle_around_monday_boundary():
    opened = ms(2026, 11, 30)  # a Monday
    assert opened == TF.W1.floor(opened)
    end = ms(2026, 12, 7)  # the next Monday
    assert closure_state(opened, TF.W1, ms(2026, 12, 6, 23, 59, 59), S) == FORMING  # Sunday night
    assert closure_state(opened, TF.W1, end + 1_000, S) == FORMING  # Monday 00:00:01
    assert closure_state(opened, TF.W1, end + 2_000, S) == CLOSED  # Monday 00:00:02


def test_week_that_spans_new_year():
    opened = ms(2026, 12, 28)  # Monday
    assert TF.W1.is_aligned(opened)
    assert closure_state(opened, TF.W1, ms(2027, 1, 4, 0, 0, 1), S) == FORMING
    assert closure_state(opened, TF.W1, ms(2027, 1, 4, 0, 0, 2), S) == CLOSED


def test_leap_day_candle():
    opened = ms(2028, 2, 29)  # 2028 is a leap year
    assert TF.D1.is_aligned(opened)
    assert closure_state(opened, TF.D1, ms(2028, 3, 1, 0, 0, 1), S) == FORMING
    assert closure_state(opened, TF.D1, ms(2028, 3, 1, 0, 0, 2), S) == CLOSED


def test_four_hour_edges():
    opened = ms(2026, 12, 7, 4)
    assert closure_state(opened, TF.H4, ms(2026, 12, 7, 8) + S - 1, S) == FORMING
    assert closure_state(opened, TF.H4, ms(2026, 12, 7, 8) + S, S) == CLOSED


def test_candle_opening_exactly_now_is_forming_and_later_is_future():
    now = ms(2026, 12, 7, 12)
    assert closure_state(now, TF.M1, now, S) == FORMING
    assert closure_state(now + 1, TF.M1, now, S) == FUTURE


def test_zero_settle_margin():
    assert closure_state(0, TF.M1, 60_000, 0) == CLOSED
    assert closure_state(0, TF.M1, 59_999, 0) == FORMING


def test_latest_closed_open():
    # At 12:03:01 the 12:00 five-minute candle is still forming, so the newest closed one opened at 11:55.
    assert latest_closed_open_ms(TF.M5, ms(2026, 12, 7, 12, 3, 1), S) == ms(2026, 12, 7, 11, 55)
    assert latest_closed_open_ms(TF.M5, ms(2026, 12, 7, 12, 5, 1), S) == ms(2026, 12, 7, 11, 55)  # not settled yet
    assert latest_closed_open_ms(TF.M5, ms(2026, 12, 7, 12, 5, 2), S) == ms(2026, 12, 7, 12, 0)
    assert latest_closed_open_ms(TF.M1, 1_000, S) is None  # nothing has closed since the epoch


def test_latest_closed_candle_really_is_closed_and_the_next_is_not():
    now = ms(2026, 12, 7, 9, 41, 17, 123)
    for tf in TF:
        latest = latest_closed_open_ms(tf, now, S)
        assert latest is not None
        assert closure_state(latest, tf, now, S) == CLOSED
        assert closure_state(latest + tf.duration_ms, tf, now, S) == FORMING


def test_next_candle_due():
    last = ms(2026, 12, 7, 12)
    due = next_candle_due_ms(TF.H1, last, S)
    assert due == ms(2026, 12, 7, 14) + S
    assert closure_state(last + TF.H1.duration_ms, TF.H1, due, S) == CLOSED
    assert closure_state(last + TF.H1.duration_ms, TF.H1, due - 1, S) == FORMING


# --- exchange clock ---

def test_offset_measurement_uses_round_trip_midpoint():
    off = measure_offset(server_time_ms=10_000, local_before_ms=1_000, local_after_ms=1_200)
    assert off.offset_ms == 10_000 - 1_100
    assert off.measured_at_ms == 1_200


def test_backwards_local_clock_during_measurement_rejected():
    with pytest.raises(ValueError):
        measure_offset(10_000, 1_200, 1_000)


def test_exchange_now_applies_offset():
    off = measure_offset(100_000, 50_000, 50_000)  # exchange is 50 s ahead of us
    assert exchange_now_ms(60_000, off) == 110_000


def test_local_clock_ahead_of_exchange_does_not_close_candles_early():
    # Our clock reads 12:05:03, but the exchange is really at 12:04:58: the 12:00 candle is NOT closed.
    off = measure_offset(ms(2026, 12, 7, 12, 4, 58), ms(2026, 12, 7, 12, 5, 3), ms(2026, 12, 7, 12, 5, 3))
    local_now = ms(2026, 12, 7, 12, 5, 3)
    assert closure_state(ms(2026, 12, 7, 12), TF.M5, local_now, S) == CLOSED  # the raw local clock would be wrong...
    exchange_now = exchange_now_ms(local_now, off)
    assert exchange_now == ms(2026, 12, 7, 12, 4, 58)
    assert closure_state(ms(2026, 12, 7, 12), TF.M5, exchange_now, S) == FORMING  # ...this is right


def test_local_clock_behind_exchange_closes_on_exchange_time():
    off = measure_offset(ms(2026, 12, 7, 12, 5, 5), ms(2026, 12, 7, 12, 5, 0), ms(2026, 12, 7, 12, 5, 0))
    now = exchange_now_ms(ms(2026, 12, 7, 12, 5, 0), off)
    assert now == ms(2026, 12, 7, 12, 5, 5)
    assert closure_state(ms(2026, 12, 7, 12), TF.M5, now, S) == CLOSED


def test_unknown_stale_or_backwards_clock_offset_fails_closed():
    off = measure_offset(100_000, 100_000, 100_000)
    assert exchange_now_ms(100_000, None) is None
    assert exchange_now_ms(100_000 + MAX_OFFSET_AGE_MS, off) is not None  # exactly at the limit: still usable
    assert exchange_now_ms(100_000 + MAX_OFFSET_AGE_MS + 1, off) is None  # too old
    assert exchange_now_ms(99_999, off) is None  # our clock moved backwards since the measurement


# --- clock safety limits (review finding 2) ---

from tradeplat.market_data.closure import (  # noqa: E402
    MAX_OFFSET_MS,
    MAX_ROUND_TRIP_MS,
    OFFSET_WARN_MS,
    ClockMeasurementRejected,
    ClockOffset,
)

SERVER = ms(2026, 12, 7, 12)  # a plausible server time (ms)


def test_the_limits_are_the_approved_values():
    assert (MAX_ROUND_TRIP_MS, MAX_OFFSET_MS, OFFSET_WARN_MS, DEFAULT_SETTLE_MS) == (2_000, 60_000, 2_000, 2_000)


@pytest.mark.parametrize(("round_trip", "accepted"), [(0, True), (1_999, True), (2_000, True), (2_001, False)])
def test_round_trip_limit_boundary(round_trip, accepted):
    before = SERVER
    if accepted:
        assert measure_offset(SERVER, before, before + round_trip).measured_at_ms == before + round_trip
    else:
        with pytest.raises(ClockMeasurementRejected, match="took 2001 ms"):
            measure_offset(SERVER, before, before + round_trip)


@pytest.mark.parametrize("bad_server_time", [0, -1, -SERVER])
def test_non_positive_server_time_is_refused(bad_server_time):
    with pytest.raises(ClockMeasurementRejected):
        measure_offset(bad_server_time, SERVER, SERVER)


def test_rejected_measurement_is_still_a_value_error():
    assert issubclass(ClockMeasurementRejected, ValueError)


@pytest.mark.parametrize(("offset", "usable"), [
    (0, True), (59_999, True), (60_000, True), (60_001, False),
    (-59_999, True), (-60_000, True), (-60_001, False),
])
def test_offset_limit_boundary(offset, usable):
    local = ms(2026, 12, 7, 12)
    measured = measure_offset(local + offset, local, local)
    assert measured.offset_ms == offset
    assert measured.is_plausible is usable
    expected = local + offset if usable else None
    assert exchange_now_ms(local, measured) == expected


@pytest.mark.parametrize(("offset", "suspicious"), [
    (0, False), (1_999, False), (2_000, False), (2_001, True), (-2_000, False), (-2_001, True), (60_000, True),
])
def test_warning_threshold_boundary(offset, suspicious):
    assert ClockOffset(offset, 0).is_suspicious is suspicious


def test_server_time_in_seconds_instead_of_milliseconds_cannot_close_a_forming_candle():
    local = ms(2026, 12, 7, 12, 0, 30)  # the 12:00 hourly candle is forming
    wrong_units = measure_offset(local // 1000, local, local)  # seconds, not ms: ~1,000x too small
    assert exchange_now_ms(local, wrong_units) is None


def test_server_time_far_in_the_future_cannot_close_a_forming_candle():
    local = ms(2026, 12, 7, 12, 0, 30)
    a_year_ahead = measure_offset(local + 365 * 86_400_000, local, local)
    assert exchange_now_ms(local, a_year_ahead) is None
    one_hour_ahead = measure_offset(local + 3_600_000, local, local)
    assert exchange_now_ms(local, one_hour_ahead) is None


def test_stale_and_backwards_protections_still_apply_with_the_new_limits():
    off = measure_offset(SERVER, SERVER, SERVER)
    assert exchange_now_ms(SERVER + MAX_OFFSET_AGE_MS, off) == SERVER + MAX_OFFSET_AGE_MS
    assert exchange_now_ms(SERVER + MAX_OFFSET_AGE_MS + 1, off) is None
    assert exchange_now_ms(SERVER - 1, off) is None
    assert exchange_now_ms(SERVER, None) is None


def test_settlement_boundary_is_exactly_two_seconds():
    opened, end = ms(2026, 12, 7, 12), ms(2026, 12, 7, 13)
    assert closure_state(opened, TF.H1, end + 1_999) == FORMING
    assert closure_state(opened, TF.H1, end + 2_000) == CLOSED


def test_epoch_boundary_for_latest_closed_candle():
    assert latest_closed_open_ms(TF.M1, 60_000 + S - 1) is None  # first candle (opens at 0) not settled yet
    assert latest_closed_open_ms(TF.M1, 60_000 + S) == 0
    first_week = TF.W1.anchor_ms
    assert latest_closed_open_ms(TF.W1, first_week + TF.W1.duration_ms + S - 1) is None
    assert latest_closed_open_ms(TF.W1, first_week + TF.W1.duration_ms + S) == first_week
    assert latest_closed_open_ms(TF.W1, TF.W1.duration_ms) is None  # first partial week: no weekly candle yet
