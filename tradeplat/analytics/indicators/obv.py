"""OBV (M3.8): the first value is 0; then add the candle's volume when the close rose, subtract it when the close fell,
and leave it unchanged on an equal close. A running sum in a fixed left-to-right order, so a prefix is bit-identical.
There is no warm-up: every index has a value.
"""
from tradeplat.analytics.indicators.common import IndicatorSeries, wrap
from tradeplat.analytics.series import Series


def obv(series: Series) -> IndicatorSeries:
    close, volume = series.close, series.volume
    out: list[float | None] = [0.0]
    total = 0.0
    for i in range(1, len(close)):
        if close[i] > close[i - 1]:
            total += volume[i]
        elif close[i] < close[i - 1]:
            total -= volume[i]
        out.append(total)
    return wrap("obv", 1, series, out)
