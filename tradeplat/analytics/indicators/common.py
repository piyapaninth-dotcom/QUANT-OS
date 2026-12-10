"""Shared pieces of every indicator: the aligned result type, parameter checks, and the metadata wrapper."""
from dataclasses import dataclass

from tradeplat.analytics.errors import InvalidParameter
from tradeplat.analytics.series import Series
from tradeplat.core.timeframes import Timeframe


@dataclass(frozen=True)
class IndicatorSeries:
    """Indicator values aligned one-to-one with the source series, plus when each value became knowable."""
    name: str
    period: int
    timeframe: Timeframe
    open_time_ms: tuple[int, ...]  # the source candle of each value
    available_at_ms: tuple[int, ...]  # when that value was knowable: candle close plus the settle margin
    values: tuple[float | None, ...]
    source_fingerprint: str

    def __len__(self) -> int:
        return len(self.values)


def check_period(period: object, name: str = "period") -> int:
    if isinstance(period, bool) or not isinstance(period, int) or period < 1:
        raise InvalidParameter(f"{name} must be a positive integer")
    return period


def wrap(name: str, period: int, series: Series, values: list[float | None]) -> IndicatorSeries:
    return IndicatorSeries(name, period, series.timeframe, series.open_time_ms, series.available_at_ms,
                           tuple(values), series.fingerprint)
