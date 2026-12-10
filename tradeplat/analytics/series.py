"""The analytics boundary: validated, immutable candle series (M3.2).

`build_series` is the only way in. It never sorts, repairs, interpolates, back-fills or drops anything: a series is
either clean or it is rejected with the reason. Closure is judged only against the explicit `as_of_ms` (the trusted
exchange time); this module never reads a clock.

Decimal to float happens exactly once, here, with `float()`. The floats are for analysis only. Each bar carries
`available_at_ms = open + duration + settle`, the first moment its values were knowable (the closure rule of D-014).

The fingerprint identifies the DATA, so a corrected candle (D-015) gives a different one. It is SHA-256 over a fixed
text form: format version, identity, timeframe, then for every bar its open time and the canonical text of open, high,
low, close, volume, quote volume, trade count and the provider's close time; a missing optional value is written "~", so
it never equals a zero. It excludes only retrieval provenance (`fetched_at`, `source`).
"""
import hashlib
import math
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal

from tradeplat.analytics.errors import GapInSeries, InvalidSeries, MissingTrustedTime
from tradeplat.core.decimals import canonical_text
from tradeplat.core.timeframes import Timeframe
from tradeplat.market_data.closure import DEFAULT_SETTLE_MS, ClosureState, closure_state
from tradeplat.market_data.models import Candle, Exchange
from tradeplat.market_data.validation import candle_problems

FINGERPRINT_VERSION = "analytics-series-v2"


@dataclass(frozen=True)
class Series:
    """An immutable, validated, gap-free run of CLOSED candles. All sequences have the same length."""
    exchange: Exchange
    symbol: str
    timeframe: Timeframe
    open_time_ms: tuple[int, ...]
    available_at_ms: tuple[int, ...]
    open: tuple[float, ...]
    high: tuple[float, ...]
    low: tuple[float, ...]
    close: tuple[float, ...]
    volume: tuple[float, ...]
    as_of_ms: int
    settle_ms: int
    fingerprint: str

    def __len__(self) -> int:
        return len(self.open_time_ms)


def _to_float(value: Decimal) -> float:
    """The one Decimal to float conversion. Refuses anything that does not become a finite float."""
    result = float(value)
    if not math.isfinite(result):
        raise InvalidSeries(f"value {value} does not convert to a finite float")
    return result


def _optional(value: Decimal | int | None) -> str:
    if value is None:
        return "~"  # cannot be produced by canonical_text or str(int), so None never collides with 0
    return canonical_text(value) if isinstance(value, Decimal) else str(value)


def _fingerprint(candles: Sequence[Candle]) -> str:
    first = candles[0]
    parts = [FINGERPRINT_VERSION, first.exchange.value, first.symbol, first.timeframe.value]
    for c in candles:
        parts.append("|".join((str(c.open_time_ms), canonical_text(c.open), canonical_text(c.high),
                               canonical_text(c.low), canonical_text(c.close), canonical_text(c.volume),
                               _optional(c.quote_volume), _optional(c.trade_count),
                               _optional(c.provider_close_time_ms))))
    return hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest()


def _check_time(as_of_ms: object, settle_ms: object) -> tuple[int, int]:
    if as_of_ms is None or isinstance(as_of_ms, bool) or not isinstance(as_of_ms, int) or as_of_ms < 0:
        raise MissingTrustedTime("as_of_ms must be the trusted exchange time as a non-negative integer (ms)")
    if isinstance(settle_ms, bool) or not isinstance(settle_ms, int) or settle_ms < 0:
        raise InvalidSeries("settle_ms must be a non-negative integer (ms)")
    return as_of_ms, settle_ms


def _find_gaps(candles: Sequence[Candle]) -> tuple[tuple[int, int], ...]:
    step = candles[0].timeframe.duration_ms
    return tuple((a.open_time_ms, b.open_time_ms) for a, b in zip(candles, candles[1:], strict=False)
                 if b.open_time_ms - a.open_time_ms != step)


def _validate(candles: Sequence[Candle], as_of_ms: int, settle_ms: int, *, allow_gaps: bool) -> None:
    if not candles:
        raise InvalidSeries("the candle sequence is empty: identity and timeframe cannot be determined")
    first = candles[0]
    for c in candles:
        if (c.exchange, c.symbol, c.timeframe) != (first.exchange, first.symbol, first.timeframe):
            raise InvalidSeries("candles mix exchanges, symbols or timeframes")
    for a, b in zip(candles, candles[1:], strict=False):
        if b.open_time_ms == a.open_time_ms:
            raise InvalidSeries(f"duplicate open time {b.open_time_ms}")
        if b.open_time_ms < a.open_time_ms:
            raise InvalidSeries("candles are not in strictly increasing time order (nothing is sorted for you)")
    for c in candles:
        if not c.timeframe.is_aligned(c.open_time_ms):
            raise InvalidSeries(f"open time {c.open_time_ms} is not on the {c.timeframe.value} grid")
        problems = candle_problems(c)
        if problems:
            raise InvalidSeries(f"candle at {c.open_time_ms} is invalid: {', '.join(p.value for p in problems)}")
        state = closure_state(c.open_time_ms, c.timeframe, as_of_ms, settle_ms)
        if state is not ClosureState.CLOSED:
            raise InvalidSeries(f"candle at {c.open_time_ms} is {state.value} at as_of_ms {as_of_ms}, not closed")
    gaps = _find_gaps(candles)
    if gaps and not allow_gaps:
        raise GapInSeries(f"{len(gaps)} gap(s) between consecutive candles", gaps)


def _assemble(candles: Sequence[Candle], as_of_ms: int, settle_ms: int) -> Series:
    first = candles[0]
    duration = first.timeframe.duration_ms
    return Series(
        exchange=first.exchange, symbol=first.symbol, timeframe=first.timeframe,
        open_time_ms=tuple(c.open_time_ms for c in candles),
        available_at_ms=tuple(c.open_time_ms + duration + settle_ms for c in candles),
        open=tuple(_to_float(c.open) for c in candles), high=tuple(_to_float(c.high) for c in candles),
        low=tuple(_to_float(c.low) for c in candles), close=tuple(_to_float(c.close) for c in candles),
        volume=tuple(_to_float(c.volume) for c in candles),
        as_of_ms=as_of_ms, settle_ms=settle_ms, fingerprint=_fingerprint(candles))


def build_series(candles: Sequence[Candle], as_of_ms: int | None, settle_ms: int = DEFAULT_SETTLE_MS) -> Series:
    """A validated Series, or an InvalidSeries (GapInSeries for gaps, MissingTrustedTime for a missing as_of_ms)."""
    as_of, settle = _check_time(as_of_ms, settle_ms)
    _validate(candles, as_of, settle, allow_gaps=False)
    return _assemble(candles, as_of, settle)


@dataclass(frozen=True)
class ContiguousTail:
    series: Series
    discarded_count: int  # candles before the newest gap-free run that were left out
    gaps: tuple[tuple[int, int], ...]  # every (previous_open_ms, next_open_ms) gap found, oldest first


def contiguous_tail(
    candles: Sequence[Candle], as_of_ms: int | None, settle_ms: int = DEFAULT_SETTLE_MS
) -> ContiguousTail:
    """Explicit opt-in for gappy data: the newest gap-free run, with what was left out reported, never hidden.

    Everything else is as strict as `build_series`. With no gap the result is the whole series and `gaps` is empty.
    """
    as_of, settle = _check_time(as_of_ms, settle_ms)
    _validate(candles, as_of, settle, allow_gaps=True)
    gaps = _find_gaps(candles)
    start = 0
    if gaps:
        newest_after = gaps[-1][1]
        start = next(i for i, c in enumerate(candles) if c.open_time_ms == newest_after)
    return ContiguousTail(_assemble(candles[start:], as_of, settle), start, gaps)
