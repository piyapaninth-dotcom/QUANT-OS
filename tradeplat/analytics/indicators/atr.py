"""ATR, Wilder (M3.3).

True range for t >= 1: max(high - low, |high - previous close|, |low - previous close|). The first ATR (index `period`)
is the simple mean of TR_1..TR_period; after that ATR = (previous * (period - 1) + TR) / period. Index 0 has no true
range (no previous close), so the first `period` values are None.
"""
import math

from tradeplat.analytics.indicators.common import IndicatorSeries, check_period, wrap
from tradeplat.analytics.series import Series


def true_range(series: Series) -> list[float | None]:
    """TR per candle; None at index 0."""
    h, lo, c = series.high, series.low, series.close
    return [None] + [max(h[i] - lo[i], abs(h[i] - c[i - 1]), abs(lo[i] - c[i - 1])) for i in range(1, len(c))]


def atr(series: Series, period: int = 14) -> IndicatorSeries:
    n = check_period(period)
    out: list[float | None] = [None] * len(series)
    if len(series) <= n:
        return wrap("atr", n, series, out)
    tr = [0.0 if v is None else v for v in true_range(series)]  # index 0 is never read below
    previous = math.fsum(tr[1:n + 1]) / n
    out[n] = previous
    for i in range(n + 1, len(tr)):
        previous = (previous * (n - 1) + tr[i]) / n
        out[i] = previous
    return wrap("atr", n, series, out)
