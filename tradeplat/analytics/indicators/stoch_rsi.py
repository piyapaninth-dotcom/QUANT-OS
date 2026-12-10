"""Stochastic RSI (M3.8), on a 0 to 100 scale, built on the approved Wilder RSI.

raw_t = 100 * (RSI_t - min RSI) / (max RSI - min RSI) over the last `stoch_period` RSI values (current included).
A zero range (every RSI in the window equal, for example a flat or one-way market) gives the neutral value 50.
K = simple mean of the last `k_smooth` raw values; D = simple mean of the last `d_smooth` K values.
First valid indices with the defaults (14, 14, 3, 3): RSI 14, raw 14 + 14 - 1 = 27, K 29, D 31. Earlier values are None.
"""
import math
from dataclasses import dataclass

from tradeplat.analytics.indicators.common import IndicatorSeries, check_period, wrap
from tradeplat.analytics.indicators.rsi import rsi
from tradeplat.analytics.series import Series


@dataclass(frozen=True)
class StochRsiResult:
    raw: IndicatorSeries
    k: IndicatorSeries
    d: IndicatorSeries


def _mean_of_window(values: list[float | None], first_valid: int, n: int) -> list[float | None]:
    out: list[float | None] = [None] * len(values)
    for i in range(first_valid + n - 1, len(values)):
        window = values[i - n + 1:i + 1]
        out[i] = math.fsum(v for v in window if v is not None) / n
    return out


def stoch_rsi(series: Series, rsi_period: int = 14, stoch_period: int = 14, k_smooth: int = 3,
              d_smooth: int = 3) -> StochRsiResult:
    r = check_period(rsi_period, "rsi_period")
    w = check_period(stoch_period, "stoch_period")
    ks = check_period(k_smooth, "k_smooth")
    ds = check_period(d_smooth, "d_smooth")
    values = rsi(series, r).values
    raw: list[float | None] = [None] * len(values)
    for i in range(r + w - 1, len(values)):
        window = [v for v in values[i - w + 1:i + 1] if v is not None]
        low, high = min(window), max(window)
        current = values[i]
        raw[i] = 50.0 if high == low or current is None else 100.0 * (current - low) / (high - low)
    k = _mean_of_window(raw, r + w - 1, ks)
    d = _mean_of_window(k, r + w - 1 + ks - 1, ds)
    return StochRsiResult(wrap("stoch_rsi_raw", w, series, raw), wrap("stoch_rsi_k", ks, series, k),
                          wrap("stoch_rsi_d", ds, series, d))
