"""CCI (M3.8): typical price tp = (high + low + close) / 3; CCI = (tp - SMA(tp)) / (0.015 * mean deviation), where the
mean deviation is the mean absolute distance of the last `period` typical prices from their mean. A window whose typical
prices are all equal has zero deviation and gives the neutral value 0 (checked exactly, so rounding in the mean cannot
produce a spurious large value). First valid index period - 1.
"""
import math

from tradeplat.analytics.indicators.common import IndicatorSeries, check_period, wrap
from tradeplat.analytics.series import Series

CONSTANT = 0.015


def cci(series: Series, period: int = 20) -> IndicatorSeries:
    n = check_period(period)
    tp = [(h + lo + c) / 3.0 for h, lo, c in zip(series.high, series.low, series.close, strict=True)]
    out: list[float | None] = [None] * len(tp)
    for i in range(n - 1, len(tp)):
        window = tp[i - n + 1:i + 1]
        if max(window) == min(window):
            out[i] = 0.0
            continue
        mean = math.fsum(window) / n
        deviation = math.fsum(abs(x - mean) for x in window) / n
        out[i] = (tp[i] - mean) / (CONSTANT * deviation)
    return wrap("cci", n, series, out)
