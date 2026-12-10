"""SMA and EMA on the close (M3.2).

Both return one value per candle: `None` during warm-up (never NaN, never zero), the first value at index period - 1.
Every value uses only the current and earlier candles, with a fixed operation order, so a prefix of the series gives
bit-identical results (the look-ahead tests prove it).

SMA: `math.fsum` of the last `period` closes divided by `period`. fsum is exactly rounded, so the result does not
depend on how the window was reached.
shortcut: O(n * period); switch to a rolling sum only with a new equivalence proof.
EMA: alpha = 2 / (period + 1); seeded with the SMA of the first `period` closes at index period - 1, then
`alpha * close + (1 - alpha) * previous`.
"""
import math
from collections.abc import Sequence

from tradeplat.analytics.indicators.common import IndicatorSeries, check_period, wrap
from tradeplat.analytics.series import Series

__all__ = ["IndicatorSeries", "ema", "ema_of", "sma"]


def sma(series: Series, period: int) -> IndicatorSeries:
    n = check_period(period)
    close = series.close
    out: list[float | None] = [None] * len(close)
    for i in range(n - 1, len(close)):
        out[i] = math.fsum(close[i - n + 1:i + 1]) / n
    return wrap("sma", n, series, out)


def ema_of(values: Sequence[float], n: int) -> list[float | None]:
    """SMA-seeded EMA of a plain list: None before index n - 1. Shared by `ema` and MACD's signal line."""
    out: list[float | None] = [None] * len(values)
    if len(values) < n:
        return out
    alpha = 2.0 / (n + 1)
    previous = math.fsum(values[:n]) / n
    out[n - 1] = previous
    for i in range(n, len(values)):
        previous = alpha * values[i] + (1.0 - alpha) * previous
        out[i] = previous
    return out


def ema(series: Series, period: int) -> IndicatorSeries:
    n = check_period(period)
    return wrap("ema", n, series, ema_of(series.close, n))
