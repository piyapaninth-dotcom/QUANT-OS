"""A pure market-data freshness evaluator (M2-C3a). No clock, database, network, app state or global state.

It answers one question for one series: is the newest STORED candle recent enough, judged against a TRUSTED exchange
time that the caller supplies? It never substitutes the local clock and never defaults to FRESH: whenever the inputs
cannot establish freshness the answer is UNKNOWN, and UNKNOWN must not be read as healthy.

FORMULA (integer milliseconds only). expected = `latest_closed_open_ms(timeframe, trusted_ms, settle_ms)`: the newest
candle that is CLOSED at the trusted time, settle margin included, so a forming candle is never the target.
lag_candles = (expected - latest_stored) / duration, exact because both lie on the timeframe grid (weeks on the Monday
grid). FRESH when lag_candles <= tolerance_candles (equality is FRESH), STALE when it is larger.

STATES. FRESH, STALE, MISSING (trusted time and an expected candle exist, nothing stored) and UNKNOWN (trusted time is
absent or refused, no candle can be closed yet, or the stored candle is LATER than the newest closed one: a forming
candle was stored or the clock is wrong). Freshness says nothing about holes in older history: a FRESH series can still
be incomplete, and completeness is a separate question this module does not answer.

`trusted_effective_ms` is `TrustedNow.effective_ms`, or the `ClockRefusal` the clock produced, or None. This module
does not create or judge trust; it only refuses to guess.
"""
import re
from dataclasses import dataclass
from enum import StrEnum

from tradeplat.core.timeframes import Timeframe
from tradeplat.market_data.closure import DEFAULT_SETTLE_MS, latest_closed_open_ms
from tradeplat.market_data.models import SYMBOL_PATTERN, Exchange
from tradeplat.market_data.trusted_clock import ClockRefusal

DEFAULT_TOLERANCE_CANDLES = 1
MAX_SETTLE_MS = 3_600_000  # an hour: anything larger is a mistake, not a margin


class FreshnessState(StrEnum):
    FRESH = "FRESH"
    STALE = "STALE"
    MISSING = "MISSING"
    UNKNOWN = "UNKNOWN"  # never to be read as healthy


class FreshnessReason(StrEnum):
    WITHIN_TOLERANCE = "WITHIN_TOLERANCE"
    BEYOND_TOLERANCE = "BEYOND_TOLERANCE"
    NO_CANDLE_STORED = "NO_CANDLE_STORED"
    NO_TRUSTED_TIME = "NO_TRUSTED_TIME"  # nothing was supplied
    NO_OFFSET = ClockRefusal.NO_OFFSET.value  # the four refusals of the trusted clock, by their own names
    OFFSET_NOT_TRUSTED = ClockRefusal.OFFSET_NOT_TRUSTED.value
    LOCAL_CLOCK_BACKWARDS = ClockRefusal.LOCAL_CLOCK_BACKWARDS.value
    EFFECTIVE_TIME_REGRESSED = ClockRefusal.EFFECTIVE_TIME_REGRESSED.value
    NO_CLOSED_CANDLE_YET = "NO_CLOSED_CANDLE_YET"  # the trusted time is too close to the epoch for any closed candle
    FUTURE_CANDLE = "FUTURE_CANDLE"  # the stored candle is not closed at the trusted time


class InvalidFreshnessInput(ValueError):
    """The series, a timestamp or a setting is malformed. Nothing is evaluated."""


@dataclass(frozen=True)
class FreshnessResult:
    series: tuple[Exchange, str, Timeframe]
    state: FreshnessState
    reason: FreshnessReason
    latest_stored_open_ms: int | None
    expected_open_ms: int | None  # the newest candle closed at the trusted time; None when there is no trusted time
    lag_candles: int | None
    lag_ms: int | None
    tolerance_candles: int


def _int(value: object, name: str, *, minimum: int = 0) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise InvalidFreshnessInput(f"{name} must be an integer")
    if value < minimum:
        raise InvalidFreshnessInput(f"{name} must be at least {minimum}")
    return value


def evaluate_freshness(
    series: tuple[Exchange, str, Timeframe],
    latest_stored_open_ms: int | None,
    trusted_effective_ms: int | ClockRefusal | None,
    *,
    tolerance_candles: int = DEFAULT_TOLERANCE_CANDLES,
    settle_ms: int = DEFAULT_SETTLE_MS,
) -> FreshnessResult:
    if not (isinstance(series, tuple) and len(series) == 3):
        raise InvalidFreshnessInput("series is (exchange, symbol, timeframe)")
    exchange, symbol, timeframe = series
    if not isinstance(exchange, Exchange) or not isinstance(timeframe, Timeframe):
        raise InvalidFreshnessInput("series is (Exchange, symbol, Timeframe)")
    if not isinstance(symbol, str) or not re.fullmatch(SYMBOL_PATTERN, symbol):
        raise InvalidFreshnessInput("invalid symbol")
    tolerance = _int(tolerance_candles, "tolerance_candles")
    settle = _int(settle_ms, "settle_ms")
    if settle > MAX_SETTLE_MS:
        raise InvalidFreshnessInput(f"settle_ms must be at most {MAX_SETTLE_MS}")
    latest = None
    if latest_stored_open_ms is not None:
        latest = _int(latest_stored_open_ms, "latest_stored_open_ms")
        if not timeframe.is_aligned(latest):
            raise InvalidFreshnessInput("latest_stored_open_ms is not on the timeframe grid")
    trusted: int | None = None
    if isinstance(trusted_effective_ms, ClockRefusal):
        return _unknown(series, latest, tolerance, FreshnessReason(trusted_effective_ms.value))
    if trusted_effective_ms is None:
        return _unknown(series, latest, tolerance, FreshnessReason.NO_TRUSTED_TIME)
    trusted = _int(trusted_effective_ms, "trusted_effective_ms")

    expected = latest_closed_open_ms(timeframe, trusted, settle)
    if expected is None:
        return _unknown(series, latest, tolerance, FreshnessReason.NO_CLOSED_CANDLE_YET)
    if latest is None:
        return FreshnessResult(series, FreshnessState.MISSING, FreshnessReason.NO_CANDLE_STORED, None, expected,
                               None, None, tolerance)
    if latest > expected:
        return FreshnessResult(series, FreshnessState.UNKNOWN, FreshnessReason.FUTURE_CANDLE, latest, expected,
                               None, None, tolerance)
    lag_candles = (expected - latest) // timeframe.duration_ms
    lag_ms = lag_candles * timeframe.duration_ms
    fresh = lag_candles <= tolerance
    return FreshnessResult(
        series, FreshnessState.FRESH if fresh else FreshnessState.STALE,
        FreshnessReason.WITHIN_TOLERANCE if fresh else FreshnessReason.BEYOND_TOLERANCE,
        latest, expected, lag_candles, lag_ms, tolerance)


def _unknown(series: tuple[Exchange, str, Timeframe], latest: int | None, tolerance: int,
             reason: FreshnessReason) -> FreshnessResult:
    return FreshnessResult(series, FreshnessState.UNKNOWN, reason, latest, None, None, None, tolerance)
