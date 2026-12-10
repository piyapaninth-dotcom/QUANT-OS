"""Volume analytics on base-asset volume (M3.4). No trading signals.

volume_sma: mean of the current and previous period - 1 volumes (first value at index period - 1).
relative_volume: current volume / mean of the PREVIOUS `period` volumes (the current bar is excluded so a spike cannot
dilute its own baseline); first value at index `period`;
a zero baseline gives None, never infinity. Zero volume is valid.

M3.9 (descriptive only, never a signal):
volume_spikes: a spike is relative_volume >= threshold (default 2.0, equality counts); no ratio (warm-up or zero
baseline) means no spike. obv_trend: OBV[t] against OBV[t - period]: UP, DOWN, FLAT (exactly equal), UNDEFINED before
index `period`. vwap_deviation: 100 * (close - VWAP) / VWAP with the UTC-session VWAP; None where VWAP is None or 0.
divergence_events: over consecutive CONFIRMED pivots of the same kind, from find_pivots. Bearish: the second pivot's
high is strictly higher but OBV at that pivot candle is strictly lower. Bullish: the second low is strictly lower but
OBV is strictly higher. Equal price or equal OBV is no divergence. An event exists from the second pivot's
confirmation time on (its availability); events are listed in that order, append-only, and never altered by later bars.
"""
import math
from dataclasses import dataclass
from enum import StrEnum

from tradeplat.analytics.errors import InvalidParameter
from tradeplat.analytics.indicators.common import IndicatorSeries, check_period, wrap
from tradeplat.analytics.indicators.obv import obv
from tradeplat.analytics.indicators.vwap import vwap
from tradeplat.analytics.series import Series
from tradeplat.analytics.structure import PivotKind, find_pivots
from tradeplat.core.timeframes import Timeframe


def volume_sma(series: Series, period: int = 20) -> IndicatorSeries:
    n = check_period(period)
    vol = series.volume
    out: list[float | None] = [None] * len(vol)
    for i in range(n - 1, len(vol)):
        out[i] = math.fsum(vol[i - n + 1:i + 1]) / n
    return wrap("volume_sma", n, series, out)


def relative_volume(series: Series, period: int = 20) -> IndicatorSeries:
    n = check_period(period)
    vol = series.volume
    out: list[float | None] = [None] * len(vol)
    for i in range(n, len(vol)):
        baseline = math.fsum(vol[i - n:i]) / n
        out[i] = vol[i] / baseline if baseline > 0.0 else None
    return wrap("relative_volume", n, series, out)


@dataclass(frozen=True)
class VolumeSpikes:
    ratio: IndicatorSeries  # relative volume
    threshold: float
    is_spike: tuple[bool, ...]


def volume_spikes(series: Series, period: int = 20, threshold: float = 2.0) -> VolumeSpikes:
    if isinstance(threshold, bool) or not isinstance(threshold, (int, float)) or not math.isfinite(threshold) \
            or threshold <= 0:
        raise InvalidParameter("threshold must be a finite positive number")
    ratio = relative_volume(series, period)
    return VolumeSpikes(ratio, float(threshold), tuple(r is not None and r >= threshold for r in ratio.values))


class ObvDirection(StrEnum):
    UP = "up"
    DOWN = "down"
    FLAT = "flat"
    UNDEFINED = "undefined"


@dataclass(frozen=True)
class ObvTrend:
    period: int
    timeframe: Timeframe
    open_time_ms: tuple[int, ...]
    available_at_ms: tuple[int, ...]
    directions: tuple[ObvDirection, ...]
    source_fingerprint: str

    def __len__(self) -> int:
        return len(self.directions)


def obv_trend(series: Series, period: int = 20) -> ObvTrend:
    n = check_period(period)
    values = obv(series).values
    out = []
    for i, v in enumerate(values):
        if i < n or v is None or values[i - n] is None:
            out.append(ObvDirection.UNDEFINED)
            continue
        past = values[i - n] or 0.0
        out.append(ObvDirection.UP if v > past else ObvDirection.DOWN if v < past else ObvDirection.FLAT)
    return ObvTrend(n, series.timeframe, series.open_time_ms, series.available_at_ms, tuple(out), series.fingerprint)


def vwap_deviation(series: Series) -> IndicatorSeries:
    out: list[float | None] = []
    for c, w in zip(series.close, vwap(series).values, strict=True):
        out.append(100.0 * (c - w) / w if w is not None and w != 0.0 else None)
    return wrap("vwap_deviation", 1, series, out)


class DivergenceKind(StrEnum):
    BEARISH = "bearish"
    BULLISH = "bullish"


@dataclass(frozen=True)
class DivergenceEvent:
    kind: DivergenceKind
    first_pivot_open_ms: int
    second_pivot_open_ms: int
    first_price: float
    second_price: float
    first_obv: float
    second_obv: float
    confirmed_index: int  # the bar that confirmed the SECOND pivot
    available_at_ms: int  # that bar's availability: no earlier knowledge of this event exists
    source_fingerprint: str


def divergence_events(series: Series, left: int = 2, right: int = 2) -> tuple[DivergenceEvent, ...]:
    obv_values = obv(series).values
    previous: dict[PivotKind, tuple[int, float, float]] = {}  # kind -> (open_ms, price, obv)
    events: list[DivergenceEvent] = []
    for p in find_pivots(series, left, right):  # confirmation order
        o = obv_values[p.index]
        if o is None:  # cannot happen: OBV has no warm-up
            continue
        first = previous.get(p.kind)
        previous[p.kind] = (p.pivot_open_ms, p.price, o)
        if first is None:
            continue
        if p.kind is PivotKind.HIGH and p.price > first[1] and o < first[2]:
            kind = DivergenceKind.BEARISH
        elif p.kind is PivotKind.LOW and p.price < first[1] and o > first[2]:
            kind = DivergenceKind.BULLISH
        else:
            continue
        events.append(DivergenceEvent(kind, first[0], p.pivot_open_ms, first[1], p.price, first[2], o,
                                      p.confirmed_index, p.confirmed_at_ms, series.fingerprint))
    return tuple(events)
