"""ADX, Wilder (M3.8), with +DI and -DI.

From index 1: TR = max(H-L, |H-prevC|, |L-prevC|); up = H - prevH; down = prevL - L; +DM = up if up > down and
up > 0 else 0; -DM = down if down > up and down > 0 else 0. Wilder smoothing of TR, +DM, -DM: the first smoothed
value (index `period`) is the SUM of the first `period` values, then S = S - S / period + x. +DI = 100 *
smoothed(+DM) / smoothed(TR), -DI likewise; DX = 100 * |+DI - -DI| / (+DI + -DI). A zero smoothed TR (no range
at all) gives +DI = -DI = 0 and a zero denominator gives DX = 0: a documented neutral value. ADX: the first
value is the simple mean of the first `period` DX values (DX exists from index `period`, so ADX starts at index
2 * period - 1); after that ADX = (previous * (period - 1) + DX) / period. +DI and -DI start at index `period`.
Some libraries seed differently; this is the original Wilder convention described above.
"""
import math
from dataclasses import dataclass

from tradeplat.analytics.indicators.atr import true_range
from tradeplat.analytics.indicators.common import IndicatorSeries, check_period, wrap
from tradeplat.analytics.series import Series


@dataclass(frozen=True)
class AdxResult:
    adx: IndicatorSeries
    plus_di: IndicatorSeries
    minus_di: IndicatorSeries


def adx(series: Series, period: int = 14) -> AdxResult:
    n = check_period(period)
    size = len(series)
    a: list[float | None] = [None] * size
    p: list[float | None] = [None] * size
    m: list[float | None] = [None] * size
    if size > n:
        high, low = series.high, series.low
        tr = [0.0 if v is None else v for v in true_range(series)]  # index 0 is never read
        plus_dm = [0.0] * size
        minus_dm = [0.0] * size
        for i in range(1, size):
            up, down = high[i] - high[i - 1], low[i - 1] - low[i]
            plus_dm[i] = up if up > down and up > 0 else 0.0
            minus_dm[i] = down if down > up and down > 0 else 0.0
        s_tr, s_p, s_m = math.fsum(tr[1:n + 1]), math.fsum(plus_dm[1:n + 1]), math.fsum(minus_dm[1:n + 1])
        dx: list[float] = []
        previous_adx = 0.0
        for i in range(n, size):
            if i > n:
                s_tr += tr[i] - s_tr / n
                s_p += plus_dm[i] - s_p / n
                s_m += minus_dm[i] - s_m / n
            di_p = 100.0 * s_p / s_tr if s_tr > 0.0 else 0.0
            di_m = 100.0 * s_m / s_tr if s_tr > 0.0 else 0.0
            p[i], m[i] = di_p, di_m
            total = di_p + di_m
            dx.append(100.0 * abs(di_p - di_m) / total if total > 0.0 else 0.0)
            if i == 2 * n - 1:
                previous_adx = math.fsum(dx) / n
                a[i] = previous_adx
            elif i > 2 * n - 1:
                previous_adx = (previous_adx * (n - 1) + dx[-1]) / n
                a[i] = previous_adx
    return AdxResult(wrap("adx", n, series, a), wrap("plus_di", n, series, p), wrap("minus_di", n, series, m))
