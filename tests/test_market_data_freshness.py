"""The pure freshness evaluator (M2-C3a). Expected values are written out by hand, not taken from the module."""
import ast
from datetime import UTC, datetime
from pathlib import Path

import pytest

from tradeplat.core.config import ROOT
from tradeplat.core.timeframes import Timeframe
from tradeplat.market_data.freshness import (
    DEFAULT_TOLERANCE_CANDLES,
    FreshnessReason,
    FreshnessResult,
    FreshnessState,
    InvalidFreshnessInput,
    evaluate_freshness,
)
from tradeplat.market_data.models import Exchange
from tradeplat.market_data.trusted_clock import ClockRefusal


def ms(*args):
    """UTC milliseconds from a calendar date, computed by the standard library."""
    return int(datetime(*args, tzinfo=UTC).timestamp()) * 1000


MON = ms(2023, 9, 4)  # a Monday 00:00 UTC: on every timeframe grid, weeks included
SETTLE = 2_000
DURATION = {  # written out, not read from the enum
    Timeframe.M1: 60_000, Timeframe.M5: 300_000, Timeframe.M15: 900_000, Timeframe.M30: 1_800_000,
    Timeframe.H1: 3_600_000, Timeframe.H4: 14_400_000, Timeframe.D1: 86_400_000, Timeframe.W1: 604_800_000,
}
ALL = list(DURATION)
H1 = Timeframe.H1
H = DURATION[H1]
SERIES = (Exchange.BINANCE, "BTCUSDT", H1)


def ev(latest, trusted, series=SERIES, **kw):
    return evaluate_freshness(series, latest, trusted, **kw)


def test_the_eight_timeframes_are_exactly_the_ones_written_out():
    assert set(Timeframe) == set(DURATION) and all(t.duration_ms == DURATION[t] for t in Timeframe)


# --- the settle boundary, for every timeframe ---

@pytest.mark.parametrize("tf", ALL, ids=lambda t: t.value)
def test_a_candle_is_closed_exactly_at_open_plus_duration_plus_settle_and_not_one_millisecond_before(tf):
    d = DURATION[tf]
    series = (Exchange.BINANCE, "BTCUSDT", tf)
    at_boundary = ev(MON + 8 * d, MON + 10 * d + SETTLE, series)
    assert at_boundary.expected_open_ms == MON + 9 * d  # the candle opening at MON + 9d closes at MON + 10d (+ settle)
    just_before = ev(MON + 8 * d, MON + 10 * d + SETTLE - 1, series)
    assert just_before.expected_open_ms == MON + 8 * d  # still forming one millisecond earlier


# --- lag and tolerance ---

def test_lag_zero_is_fresh():
    r = ev(MON + 9 * H, MON + 10 * H + SETTLE)
    assert (r.state, r.reason) == (FreshnessState.FRESH, FreshnessReason.WITHIN_TOLERANCE)
    assert (r.lag_candles, r.lag_ms, r.expected_open_ms, r.latest_stored_open_ms) == (0, 0, MON + 9 * H, MON + 9 * H)


def test_lag_exactly_the_tolerance_is_fresh_and_one_more_is_stale():
    assert DEFAULT_TOLERANCE_CANDLES == 1
    at = ev(MON + 8 * H, MON + 10 * H + SETTLE)  # expected MON+9H, stored MON+8H: one candle behind
    assert (at.state, at.lag_candles, at.lag_ms) == (FreshnessState.FRESH, 1, H)
    over = ev(MON + 7 * H, MON + 10 * H + SETTLE)
    assert (over.state, over.reason, over.lag_candles, over.lag_ms) == (
        FreshnessState.STALE, FreshnessReason.BEYOND_TOLERANCE, 2, 2 * H)


@pytest.mark.parametrize("tolerance, latest_n, state", [
    (0, 9, FreshnessState.FRESH), (0, 8, FreshnessState.STALE), (3, 6, FreshnessState.FRESH),
    (3, 5, FreshnessState.STALE), (5, 0, FreshnessState.STALE), (10, 0, FreshnessState.FRESH),
])
def test_the_tolerance_is_configurable(tolerance, latest_n, state):
    r = ev(MON + latest_n * H, MON + 10 * H + SETTLE, tolerance_candles=tolerance)  # expected is MON + 9H
    assert r.state is state and r.tolerance_candles == tolerance


def test_the_settle_margin_is_configurable():
    r = ev(MON + 9 * H, MON + 10 * H + 500, settle_ms=500)
    assert r.expected_open_ms == MON + 9 * H and r.state is FreshnessState.FRESH
    assert ev(MON + 9 * H, MON + 10 * H + 499, settle_ms=500).expected_open_ms == MON + 8 * H


# --- missing, unknown, never fresh by default ---

def test_no_stored_candle_with_trusted_time_is_missing():
    r = ev(None, MON + 10 * H + SETTLE)
    assert (r.state, r.reason, r.expected_open_ms, r.lag_candles) == (
        FreshnessState.MISSING, FreshnessReason.NO_CANDLE_STORED, MON + 9 * H, None)


@pytest.mark.parametrize("refusal", list(ClockRefusal), ids=lambda r: r.value)
def test_every_clock_refusal_gives_unknown_with_its_own_reason(refusal):
    r = ev(MON + 9 * H, refusal)
    assert (r.state, r.reason.value) == (FreshnessState.UNKNOWN, refusal.value)
    assert r.expected_open_ms is None and r.lag_candles is None and r.latest_stored_open_ms == MON + 9 * H


def test_no_trusted_time_is_unknown_and_there_is_no_local_clock_fallback():
    r = ev(MON + 9 * H, None)
    assert (r.state, r.reason) == (FreshnessState.UNKNOWN, FreshnessReason.NO_TRUSTED_TIME)
    assert ev(None, None).state is FreshnessState.UNKNOWN  # even with nothing stored: not MISSING without trusted time


def test_unknown_is_never_fresh_whatever_else_is_supplied():
    for latest in (None, MON, MON + 9 * H, MON + 500 * H):
        for trusted in (None, *ClockRefusal):
            assert ev(latest, trusted).state is FreshnessState.UNKNOWN


def test_a_stored_candle_that_is_not_closed_at_the_trusted_time_is_unknown_never_fresh():
    forming = MON + 10 * H  # opens at the trusted instant's hour: not closed
    r = ev(forming, MON + 10 * H + 30 * 60_000)
    assert (r.state, r.reason) == (FreshnessState.UNKNOWN, FreshnessReason.FUTURE_CANDLE)
    assert r.expected_open_ms == MON + 9 * H
    assert ev(MON + 9 * H, MON + 10 * H + SETTLE - 1).state is FreshnessState.UNKNOWN  # closes one ms too late
    assert ev(MON + 9 * H, MON + 10 * H + SETTLE).state is FreshnessState.FRESH


def test_a_clock_too_close_to_the_epoch_has_no_closed_candle_and_is_unknown():
    for trusted in (0, 100, H):
        r = ev(None, trusted)
        assert (r.state, r.reason) == (FreshnessState.UNKNOWN, FreshnessReason.NO_CLOSED_CANDLE_YET)


# --- calendar grids ---

def test_daily_boundary():
    d1 = (Exchange.BINANCE, "ETHUSDT", Timeframe.D1)
    sep9, sep8 = ms(2023, 9, 9), ms(2023, 9, 8)
    assert ev(sep9, ms(2023, 9, 10) + SETTLE, d1).expected_open_ms == sep9
    r = ev(sep8, ms(2023, 9, 10) + SETTLE - 1, d1)  # Sep 9 closes at 00:00:02 on Sep 10
    assert r.expected_open_ms == sep8 and r.state is FreshnessState.FRESH and r.lag_candles == 0


def test_weekly_candles_are_on_the_monday_grid():
    w1 = (Exchange.BINANCE, "BTCUSDT", Timeframe.W1)
    sep4, aug28, sep11 = ms(2023, 9, 4), ms(2023, 8, 28), ms(2023, 9, 11)  # all Mondays
    midweek = ms(2023, 9, 13, 12)  # the week of Sep 11 is still forming: the newest closed week opened on Sep 4
    r = ev(aug28, midweek, w1)
    assert (r.expected_open_ms, r.lag_candles, r.lag_ms, r.state) == (sep4, 1, 604_800_000, FreshnessState.FRESH)
    assert ev(sep4, midweek, w1).lag_candles == 0
    assert ev(sep11, midweek, w1).reason is FreshnessReason.FUTURE_CANDLE  # the forming week
    assert ev(ms(2023, 8, 21), midweek, w1).state is FreshnessState.STALE
    assert ev(sep4, sep11 + SETTLE - 1, w1).expected_open_ms == aug28  # the week closes at Mon 00:00:02
    assert ev(sep4, sep11 + SETTLE, w1).expected_open_ms == sep4
    with pytest.raises(InvalidFreshnessInput):
        ev(ms(2023, 9, 7), midweek, w1)  # a Thursday is not a weekly candle open


def test_all_sixteen_configured_series_give_the_hand_computed_answer():
    trusted = MON + 100 * 604_800_000 + 3 * 86_400_000 + 5 * H + 123_456  # a Thursday, mid-hour
    for symbol in ("BTCUSDT", "ETHUSDT"):
        for tf, d in DURATION.items():
            series = (Exchange.BINANCE, symbol, tf)
            expected = MON + ((trusted - MON - SETTLE) // d - 1) * d  # newest slot whose end + settle <= trusted
            r = ev(expected - d, trusted, series)
            assert (r.series, r.expected_open_ms, r.lag_candles, r.state) == (series, expected, 1, FreshnessState.FRESH)
            assert ev(expected - 2 * d, trusted, series).state is FreshnessState.STALE
            assert ev(None, trusted, series).state is FreshnessState.MISSING


# --- validation ---

@pytest.mark.parametrize("series", ["bad", None, (Exchange.BINANCE, "BTCUSDT"), [Exchange.BINANCE, "BTCUSDT", H1]])
def test_a_malformed_series_is_refused(series):
    with pytest.raises(InvalidFreshnessInput):
        evaluate_freshness(series, None, MON)  # type: ignore[arg-type]


@pytest.mark.parametrize("series", [
    ("binance", "BTCUSDT", H1), (Exchange.BINANCE, "btc", H1), (Exchange.BINANCE, "BTCUSDT", "1h"),
    (Exchange.BINANCE, 5, H1), (Exchange.BINANCE, "", H1),
])
def test_an_unsupported_series_identity_is_refused(series):
    with pytest.raises(InvalidFreshnessInput):
        evaluate_freshness(series, None, MON)  # type: ignore[arg-type]


@pytest.mark.parametrize("latest", [-H, MON + 1, True, 1.5 * H, "0", MON + H // 2])
def test_a_bad_stored_open_time_is_refused(latest):
    with pytest.raises(InvalidFreshnessInput):
        ev(latest, MON + 10 * H)


@pytest.mark.parametrize("trusted", [-1, True, False, 1.5, "5", [1]])
def test_a_bad_trusted_time_is_refused(trusted):
    with pytest.raises(InvalidFreshnessInput):
        ev(MON, trusted)


@pytest.mark.parametrize("kw", [
    {"tolerance_candles": -1}, {"tolerance_candles": True}, {"tolerance_candles": 1.0}, {"tolerance_candles": "1"},
    {"settle_ms": -1}, {"settle_ms": True}, {"settle_ms": 2.5}, {"settle_ms": 3_600_001},
])
def test_a_bad_setting_is_refused(kw):
    with pytest.raises(InvalidFreshnessInput):
        ev(MON, MON + 10 * H, **kw)


def test_a_validly_typed_but_inconsistent_input_is_refused_before_any_clock_reasoning():
    with pytest.raises(InvalidFreshnessInput):
        ev(MON + 1, ClockRefusal.NO_OFFSET)  # an unaligned stored time is wrong even when time is untrusted


# --- determinism, immutability, purity ---

def test_identical_inputs_give_identical_results_and_the_result_is_immutable():
    a, b = ev(MON + 8 * H, MON + 10 * H + SETTLE), ev(MON + 8 * H, MON + 10 * H + SETTLE)
    assert a == b and isinstance(a, FreshnessResult)
    with pytest.raises(AttributeError):
        a.state = FreshnessState.STALE  # type: ignore[misc]


def test_the_module_does_no_io_reads_no_clock_and_has_no_global_state():
    source = Path(ROOT, "tradeplat", "market_data", "freshness.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported |= {a.name for a in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module)
    allowed = {"re", "dataclasses", "enum", "tradeplat.core.timeframes", "tradeplat.market_data.closure",
               "tradeplat.market_data.models", "tradeplat.market_data.trusted_clock"}
    assert imported <= allowed, imported - allowed
    for banned in ("time.", "datetime", "utcnow", "now()", "app.state", "sqlalchemy", "httpx", "open(", "random"):
        assert banned not in source, banned
    assert not any(isinstance(n, ast.Global) for n in ast.walk(tree))
