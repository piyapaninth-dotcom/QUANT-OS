"""Donchian channels (M3.8): upper = highest high and lower = lowest low of the last `period` candles, middle =
their mean. The CURRENT candle is included, so this is a descriptive channel; any breakout logic built on it
must compare against the PRIOR candle's channel, never the current one. First valid index period - 1.
"""
from dataclasses import dataclass

from tradeplat.analytics.indicators.common import IndicatorSeries, check_period, wrap
from tradeplat.analytics.series import Series


@dataclass(frozen=True)
class DonchianResult:
    upper: IndicatorSeries
    middle: IndicatorSeries
    lower: IndicatorSeries


def donchian(series: Series, period: int = 20) -> DonchianResult:
    n = check_period(period)
    size = len(series)
    up: list[float | None] = [None] * size
    mid: list[float | None] = [None] * size
    lo: list[float | None] = [None] * size
    for i in range(n - 1, size):
        top, bottom = max(series.high[i - n + 1:i + 1]), min(series.low[i - n + 1:i + 1])
        up[i], lo[i], mid[i] = top, bottom, (top + bottom) / 2.0
    return DonchianResult(wrap("donchian_upper", n, series, up), wrap("donchian_middle", n, series, mid),
                          wrap("donchian_lower", n, series, lo))
