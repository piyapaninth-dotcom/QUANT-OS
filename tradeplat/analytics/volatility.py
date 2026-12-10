"""Volatility analytics (M3.4). Measurements only: no trading signals, no strategy decisions.

atr_percent: 100 * ATR / close (ATR is the Wilder ATR of atr.py); a non-positive close is refused, never divided by.
historical_volatility: sample standard deviation (n - 1) of the last `period` log returns ln(close_t / close_(t-1)),
first value at index `period`; `period` must be at least 2 so a sample deviation exists. With annualize=True it is
multiplied by sqrt(periods per year), periods per year = 365 * 24 * 3600000 / timeframe duration (crypto trades 24/7).
volatility_regime: ATR% now / median of the previous `baseline_period` valid ATR% values (the current one is excluded).
ratio < lower is CONTRACTION, ratio > upper is EXPANSION, otherwise NORMAL (both thresholds inclusive in NORMAL);
UNDEFINED while the baseline is not available or is zero. The thresholds are research defaults, not advice.
"""
import math
import statistics
from dataclasses import dataclass
from enum import StrEnum

from tradeplat.analytics.errors import InvalidParameter, InvalidSeries
from tradeplat.analytics.indicators.atr import atr
from tradeplat.analytics.indicators.common import IndicatorSeries, check_period, wrap
from tradeplat.analytics.series import Series
from tradeplat.core.timeframes import Timeframe

YEAR_MS = 365 * 24 * 3_600_000


class Regime(StrEnum):
    CONTRACTION = "contraction"
    NORMAL = "normal"
    EXPANSION = "expansion"
    UNDEFINED = "undefined"


@dataclass(frozen=True)
class RegimeSeries:
    name: str
    timeframe: Timeframe
    open_time_ms: tuple[int, ...]
    available_at_ms: tuple[int, ...]
    regimes: tuple[Regime, ...]
    ratios: tuple[float | None, ...]  # ATR% / baseline median; None wherever the regime is UNDEFINED
    source_fingerprint: str

    def __len__(self) -> int:
        return len(self.regimes)


def _require_positive_close(series: Series) -> None:
    if any(c <= 0.0 for c in series.close):
        raise InvalidSeries("close must be positive for volatility measures")


def atr_percent(series: Series, period: int = 14) -> IndicatorSeries:
    n = check_period(period)
    _require_positive_close(series)
    raw = atr(series, n).values
    out: list[float | None] = [None if a is None else 100.0 * a / c for a, c in zip(raw, series.close, strict=True)]
    return wrap("atr_percent", n, series, out)


def historical_volatility(series: Series, period: int = 20, annualize: bool = False) -> IndicatorSeries:
    n = check_period(period)
    if n < 2:
        raise InvalidParameter("period must be at least 2 (a sample deviation needs two returns)")
    if not isinstance(annualize, bool):
        raise InvalidParameter("annualize must be True or False")
    _require_positive_close(series)
    close = series.close
    factor = math.sqrt(YEAR_MS / series.timeframe.duration_ms) if annualize else 1.0
    returns = [math.log(close[i] / close[i - 1]) for i in range(1, len(close))]  # returns[k] belongs to index k + 1
    out: list[float | None] = [None] * len(close)
    for i in range(n, len(close)):
        window = returns[i - n:i]
        mean = math.fsum(window) / n
        value = math.sqrt(math.fsum((r - mean) ** 2 for r in window) / (n - 1)) * factor
        if not math.isfinite(value):
            raise InvalidSeries(f"volatility at index {i} is not finite")
        out[i] = value
    return wrap("historical_volatility", n, series, out)


def _threshold(value: object, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value) or value <= 0:
        raise InvalidParameter(f"{name} must be a finite positive number")
    return float(value)


def volatility_regime(series: Series, atr_period: int = 14, baseline_period: int = 20, lower: float = 0.75,
                      upper: float = 1.5) -> RegimeSeries:
    a, b = check_period(atr_period, "atr_period"), check_period(baseline_period, "baseline_period")
    lo, hi = _threshold(lower, "lower"), _threshold(upper, "upper")
    if lo >= hi:
        raise InvalidParameter("lower must be smaller than upper")
    pct = atr_percent(series, a).values
    regimes = [Regime.UNDEFINED] * len(pct)
    ratios: list[float | None] = [None] * len(pct)
    for i in range(a + b, len(pct)):  # ATR% is valid from index a, so b earlier valid values exist from a + b on
        current = pct[i]
        previous = [v for v in pct[i - b:i] if v is not None]
        baseline = statistics.median(previous)
        if current is None or len(previous) != b or baseline <= 0.0:
            continue
        ratio = current / baseline
        ratios[i] = ratio
        regimes[i] = Regime.CONTRACTION if ratio < lo else Regime.EXPANSION if ratio > hi else Regime.NORMAL
    return RegimeSeries("volatility_regime", series.timeframe, series.open_time_ms, series.available_at_ms,
                        tuple(regimes), tuple(ratios), series.fingerprint)
