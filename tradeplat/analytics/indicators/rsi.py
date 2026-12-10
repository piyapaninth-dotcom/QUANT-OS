"""RSI, Wilder (M3.3).

Changes d_t = close_t - close_(t-1) for t >= 1. The first average gain and loss are the simple means of the first
`period` changes (index `period`); after that avg = (previous * (period - 1) + current) / period.
RSI = 100 * avgGain / (avgGain + avgLoss), the same value as 100 - 100 / (1 + RS) without dividing by zero:
no loss and some gain gives 100, no gain and some loss gives 0, and no movement at all gives 50 (a documented choice).
"""
import math

from tradeplat.analytics.indicators.common import IndicatorSeries, check_period, wrap
from tradeplat.analytics.series import Series


def rsi(series: Series, period: int = 14) -> IndicatorSeries:
    n = check_period(period)
    close = series.close
    out: list[float | None] = [None] * len(close)
    if len(close) <= n:
        return wrap("rsi", n, series, out)
    gains = [max(close[i] - close[i - 1], 0.0) for i in range(1, len(close))]  # gains[k] is the change at index k + 1
    losses = [max(close[i - 1] - close[i], 0.0) for i in range(1, len(close))]
    avg_gain = math.fsum(gains[:n]) / n
    avg_loss = math.fsum(losses[:n]) / n
    for i in range(n, len(close)):
        if i > n:
            avg_gain = (avg_gain * (n - 1) + gains[i - 1]) / n
            avg_loss = (avg_loss * (n - 1) + losses[i - 1]) / n
        total = avg_gain + avg_loss
        out[i] = 50.0 if total == 0.0 else 100.0 * avg_gain / total
    return wrap("rsi", n, series, out)
