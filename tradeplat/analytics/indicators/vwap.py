"""VWAP (M3.8): volume-weighted average of the typical price (high + low + close) / 3, reset every UTC day.

Each candle belongs to the UTC day of its open time (open_time_ms // 86_400_000). Within a day the value at a
candle is sum(typical * volume) / sum(volume) over that day's candles up to and including it, accumulated left
to right in a fixed order. A zero cumulative volume gives None (never a division by zero), and a later candle in
the same day recovers. This is a SESSION VWAP, never a rolling window. For timeframes of one day or longer every
candle is its own session, so the value is that candle's typical price (None if its volume is zero); a 1w candle
is one session although it spans days.
"""
from tradeplat.analytics.indicators.common import IndicatorSeries, wrap
from tradeplat.analytics.series import Series

DAY_MS = 86_400_000


def vwap(series: Series) -> IndicatorSeries:
    out: list[float | None] = []
    day = -1
    price_volume = volume_sum = 0.0
    for t, h, lo, c, v in zip(series.open_time_ms, series.high, series.low, series.close, series.volume, strict=True):
        if t // DAY_MS != day:
            day, price_volume, volume_sum = t // DAY_MS, 0.0, 0.0
        price_volume += (h + lo + c) / 3.0 * v
        volume_sum += v
        out.append(price_volume / volume_sum if volume_sum > 0.0 else None)
    return wrap("vwap", 1, series, out)
