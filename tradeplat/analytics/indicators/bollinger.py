"""Bollinger Bands (M3.3): middle = SMA(period); standard deviation is the POPULATION one (divide by n, not n - 1) of
the last `period` closes, computed in two passes around the exact-rounded mean for stability;
upper/lower = middle +/- multiplier * deviation.
"""
import math
from dataclasses import dataclass

from tradeplat.analytics.errors import InvalidParameter
from tradeplat.analytics.indicators.common import IndicatorSeries, check_period, wrap
from tradeplat.analytics.series import Series


@dataclass(frozen=True)
class BollingerResult:
    middle: IndicatorSeries
    upper: IndicatorSeries
    lower: IndicatorSeries


def bollinger(series: Series, period: int = 20, multiplier: float = 2.0) -> BollingerResult:
    n = check_period(period)
    if isinstance(multiplier, bool) or not isinstance(multiplier, int | float) or not math.isfinite(multiplier) \
            or multiplier < 0:
        raise InvalidParameter("multiplier must be a finite number, zero or more")
    close = series.close
    mid: list[float | None] = [None] * len(close)
    up: list[float | None] = [None] * len(close)
    lo: list[float | None] = [None] * len(close)
    for i in range(n - 1, len(close)):
        window = close[i - n + 1:i + 1]
        mean = math.fsum(window) / n
        deviation = math.sqrt(math.fsum((x - mean) ** 2 for x in window) / n)
        mid[i], up[i], lo[i] = mean, mean + multiplier * deviation, mean - multiplier * deviation
    return BollingerResult(wrap("bb_middle", n, series, mid), wrap("bb_upper", n, series, up),
                           wrap("bb_lower", n, series, lo))
