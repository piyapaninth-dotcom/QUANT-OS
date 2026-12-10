"""MACD (M3.3): line = EMA(fast) - EMA(slow); signal = SMA-seeded EMA(signal) of the valid line values;
histogram = line - signal. With 12/26/9 the line is first valid at index 25 and the signal and histogram at index 33.
"""
from dataclasses import dataclass

from tradeplat.analytics.errors import InvalidParameter
from tradeplat.analytics.indicators.common import IndicatorSeries, check_period, wrap
from tradeplat.analytics.indicators.moving_average import ema_of
from tradeplat.analytics.series import Series


@dataclass(frozen=True)
class MacdResult:
    line: IndicatorSeries
    signal: IndicatorSeries
    histogram: IndicatorSeries


def macd(series: Series, fast: int = 12, slow: int = 26, signal: int = 9) -> MacdResult:
    f, s, g = check_period(fast, "fast"), check_period(slow, "slow"), check_period(signal, "signal")
    if f >= s:
        raise InvalidParameter("fast must be smaller than slow")
    ema_fast, ema_slow = ema_of(series.close, f), ema_of(series.close, s)
    line: list[float | None] = [
        None if a is None or b is None else a - b for a, b in zip(ema_fast, ema_slow, strict=True)]
    first = s - 1  # the line is valid from here on, so the signal is an EMA over line[first:]
    valid = [v for v in line[first:] if v is not None]  # empty when the series is shorter than the slow period
    pad: list[float | None] = [None] * (len(line) - len(valid))
    sig = pad + ema_of(valid, g)
    hist: list[float | None] = [None if a is None or b is None else a - b for a, b in zip(line, sig, strict=True)]
    return MacdResult(wrap("macd_line", s, series, line), wrap("macd_signal", g, series, sig),
                      wrap("macd_histogram", g, series, hist))
