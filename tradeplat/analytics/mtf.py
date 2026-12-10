"""
Multi-timeframe alignment (M3.6): a higher-timeframe indicator seen from lower-timeframe rows, point-in-time safe.

A lower-timeframe row (the candle that closes at its `available_at_ms`, call it `a`) may use a higher-timeframe
value only if that higher candle was already knowable: higher `available_at_ms` <= `a` (equality is allowed).
The one candidate is the newest higher candle satisfying that, i.e. the one that opened at
`latest_closed_open_ms(higher timeframe, a)`. Nothing else is ever used: there is no interpolation and no carry-
forward. If that candle is not in the higher series the row gets None with MISSING_HTF, never an older value. If
its indicator value is still warming up the row gets None with WARMUP. Both series must use the same settle
margin, so a higher candle that closes at the same instant as the lower one is visible to it.

Because a `Series` cannot contain a gap, a missing higher candle shows up as the higher series starting later or
ending earlier than the lower rows need; those rows are MISSING_HTF. Every row carries the lower and higher
timestamps and both source fingerprints, so a corrected candle on either side is visible in the output. Only
plain `IndicatorSeries` values are aligned by `align`; no caching.

M4.2 adds the same rule for categorical state (`align_trend`, `align_regime`: the one expected higher candle, never an
older one, UNDEFINED reported as WARMUP) and for event streams (`events_known_at`: only events whose availability or
confirmation time is <= the lower row's availability, original timestamps kept, input order checked, nothing invented).
"""
from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from tradeplat.analytics.errors import InvalidParameter, InvalidSeries
from tradeplat.analytics.indicators.common import IndicatorSeries
from tradeplat.analytics.series import Series
from tradeplat.analytics.structure import Trend, TrendSeries
from tradeplat.analytics.volatility import Regime, RegimeSeries
from tradeplat.core.timeframes import Timeframe
from tradeplat.market_data.closure import latest_closed_open_ms


class AlignReason(StrEnum):
    OK = "ok"
    WARMUP = "warmup"  # the higher candle is there but its indicator has no value yet
    MISSING_HTF = "missing_htf"  # the higher candle that should be visible is not in the higher series
    NOT_YET_AVAILABLE = "not_yet_available"  # no higher candle can have closed by then


@dataclass(frozen=True)
class AlignedRow:
    open_time_ms: int  # the lower candle
    available_at_ms: int  # when the lower candle became knowable
    source_timeframe: Timeframe  # the higher timeframe the value comes from
    htf_open_ms: int | None  # the higher candle used (None when it is not in the series)
    htf_available_at_ms: int | None
    value: float | None
    reason: AlignReason


@dataclass(frozen=True)
class AlignedSeries:
    name: str
    timeframe: Timeframe  # the lower timeframe
    source_timeframe: Timeframe
    rows: tuple[AlignedRow, ...]
    lower_fingerprint: str
    source_fingerprint: str  # the higher series' fingerprint

    def __len__(self) -> int:
        return len(self.rows)


def align(lower: Series, higher: Series, values: IndicatorSeries) -> AlignedSeries:
    """`values` is an indicator computed on `higher`; the result has one row per `lower` candle."""
    if (lower.exchange, lower.symbol) != (higher.exchange, higher.symbol):
        raise InvalidSeries("lower and higher series must have the same exchange and symbol")
    if higher.timeframe.duration_ms <= lower.timeframe.duration_ms:
        raise InvalidParameter("the higher timeframe must be strictly longer than the lower timeframe")
    if lower.settle_ms != higher.settle_ms:
        raise InvalidSeries("lower and higher series must use the same settle margin")
    if values.source_fingerprint != higher.fingerprint or values.open_time_ms != higher.open_time_ms \
            or values.timeframe != higher.timeframe:
        raise InvalidSeries("the indicator values were not computed on the higher series")
    position = {t: i for i, t in enumerate(higher.open_time_ms)}
    rows: list[AlignedRow] = []
    for open_ms, avail in zip(lower.open_time_ms, lower.available_at_ms, strict=True):
        expected = latest_closed_open_ms(higher.timeframe, avail, lower.settle_ms)
        if expected is None:
            rows.append(AlignedRow(open_ms, avail, higher.timeframe, None, None, None, AlignReason.NOT_YET_AVAILABLE))
        elif expected not in position:
            rows.append(AlignedRow(open_ms, avail, higher.timeframe, None, None, None, AlignReason.MISSING_HTF))
        else:
            k = position[expected]
            value = values.values[k]
            rows.append(AlignedRow(open_ms, avail, higher.timeframe, expected, higher.available_at_ms[k], value,
                                   AlignReason.OK if value is not None else AlignReason.WARMUP))
    return AlignedSeries(values.name, lower.timeframe, higher.timeframe, tuple(rows), lower.fingerprint,
                         higher.fingerprint)


@dataclass(frozen=True)
class AlignedStateRow[T]:
    open_time_ms: int  # the lower candle
    available_at_ms: int
    source_timeframe: Timeframe
    htf_open_ms: int | None
    htf_available_at_ms: int | None
    value: T | None  # None unless reason is OK
    reason: AlignReason


@dataclass(frozen=True)
class AlignedState[T]:
    name: str
    timeframe: Timeframe
    source_timeframe: Timeframe
    rows: tuple[AlignedStateRow[T], ...]
    lower_fingerprint: str
    source_fingerprint: str

    def __len__(self) -> int:
        return len(self.rows)


def _check_pair(lower: Series, higher: Series) -> None:
    if (lower.exchange, lower.symbol) != (higher.exchange, higher.symbol):
        raise InvalidSeries("lower and higher series must have the same exchange and symbol")
    if higher.timeframe.duration_ms <= lower.timeframe.duration_ms:
        raise InvalidParameter("the higher timeframe must be strictly longer than the lower timeframe")
    if lower.settle_ms != higher.settle_ms:
        raise InvalidSeries("lower and higher series must use the same settle margin")


def _align_state[T](lower: Series, higher: Series, name: str, source_open: tuple[int, ...], source_tf: Timeframe,
                    source_fingerprint: str, states: tuple[T, ...], undefined: T) -> AlignedState[T]:
    _check_pair(lower, higher)
    if source_fingerprint != higher.fingerprint or source_open != higher.open_time_ms or source_tf != higher.timeframe:
        raise InvalidSeries("the state values were not computed on the higher series")
    position = {t: i for i, t in enumerate(higher.open_time_ms)}
    rows: list[AlignedStateRow[T]] = []
    for open_ms, avail in zip(lower.open_time_ms, lower.available_at_ms, strict=True):
        expected = latest_closed_open_ms(higher.timeframe, avail, lower.settle_ms)
        if expected is None:
            rows.append(AlignedStateRow(open_ms, avail, higher.timeframe, None, None, None,
                                        AlignReason.NOT_YET_AVAILABLE))
        elif expected not in position:
            rows.append(AlignedStateRow(open_ms, avail, higher.timeframe, None, None, None, AlignReason.MISSING_HTF))
        else:
            k = position[expected]
            value = states[k]
            known = value != undefined
            rows.append(AlignedStateRow(open_ms, avail, higher.timeframe, expected, higher.available_at_ms[k],
                                        value if known else None, AlignReason.OK if known else AlignReason.WARMUP))
    return AlignedState(name, lower.timeframe, higher.timeframe, tuple(rows), lower.fingerprint, higher.fingerprint)


def align_trend(lower: Series, higher: Series, trend: TrendSeries) -> AlignedState[Trend]:
    """The higher timeframe's trend as seen from each lower row (UNDEFINED is reported as WARMUP, value None)."""
    return _align_state(lower, higher, trend.name, trend.open_time_ms, trend.timeframe, trend.source_fingerprint,
                        trend.trends, Trend.UNDEFINED)


def align_regime(lower: Series, higher: Series, regime: RegimeSeries) -> AlignedState[Regime]:
    return _align_state(lower, higher, regime.name, regime.open_time_ms, regime.timeframe,
                        regime.source_fingerprint, regime.regimes, Regime.UNDEFINED)


def event_time(event: Any) -> int:
    """When an analytics event became knowable: `available_at_ms`, or `confirmed_at_ms` for pivots and labels."""
    t = getattr(event, "available_at_ms", None)
    if t is None:
        t = getattr(event, "confirmed_at_ms", None)
    if isinstance(t, bool) or not isinstance(t, int):
        raise InvalidSeries(f"{type(event).__name__} has no availability or confirmation time")
    return t


def events_known_at[E](events: Sequence[E], at_ms: int) -> tuple[E, ...]:
    """The events knowable at `at_ms` (time <= at_ms; equality is allowed), in their original order.

    The stream must already be in non-decreasing time order and contain no event twice; anything else is refused, not
    repaired. Several events may legitimately share one timestamp (for example two pivots confirmed by the same bar).
    """
    if isinstance(at_ms, bool) or not isinstance(at_ms, int) or at_ms < 0:
        raise InvalidParameter("at_ms must be a non-negative integer")
    times = [event_time(e) for e in events]
    if any(b < a for a, b in zip(times, times[1:], strict=False)):
        raise InvalidSeries("events must be in non-decreasing availability order")
    if len(set(events)) != len(events):
        raise InvalidSeries("the event stream contains a duplicate event")
    return tuple(e for e, t in zip(events, times, strict=True) if t <= at_ms)
