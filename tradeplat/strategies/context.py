"""The immutable market context a strategy evaluates (M4.2).

Indicator observations are named "<indicator>_<period>" (e.g. "ema_20") so two periods of one indicator coexist.
Everything in a context is provably knowable at its decision time. The decision candle is the LAST candle of the lower
series and `decision_time_ms` is that candle's availability time (close plus settle margin); `as_of_ms` is the trusted
exchange time the caller evaluates at and must be >= the decision time. A later `as_of_ms` never exposes anything newer:
every higher-timeframe value is chosen by the lower row's availability (never by as_of_ms), and events are filtered by
the decision time. Missing, warming-up or not-yet-available inputs are carried as explicit `ObservationReason`s, never
filled, defaulted or carried forward. The builder refuses mixed identities, mismatched fingerprints, bad timeframe
relations and unordered event streams instead of repairing them. No clock, database or network is used.
"""
from dataclasses import dataclass
from typing import Any

from tradeplat.analytics.errors import AnalyticsError
from tradeplat.analytics.indicators.common import IndicatorSeries
from tradeplat.analytics.mtf import (
    AlignReason,
    align,
    align_regime,
    align_trend,
    events_known_at,
)
from tradeplat.analytics.series import Series
from tradeplat.analytics.structure import Trend, TrendSeries
from tradeplat.analytics.volatility import Regime as VolRegime
from tradeplat.analytics.volatility import RegimeSeries
from tradeplat.core.timeframes import Timeframe
from tradeplat.strategies.errors import InvalidContext


@dataclass(frozen=True)
class EventStream:
    """Analytics events from one series, with the provenance the context verifies (the series fingerprint)."""
    name: str
    timeframe: Timeframe
    source_fingerprint: str
    events: tuple[Any, ...]


@dataclass(frozen=True)
class TimeframeInputs:
    """One timeframe's validated series plus the analytics computed on it."""
    series: Series
    indicators: tuple[IndicatorSeries, ...] = ()
    trend: TrendSeries | None = None
    regime: RegimeSeries | None = None
    event_streams: tuple[EventStream, ...] = ()


@dataclass(frozen=True)
class Observation[T]:
    """One value as seen at the decision time, with where it came from and why it may be missing."""
    name: str
    timeframe: Timeframe  # the timeframe the value was computed on
    source_candle_open_ms: int | None
    available_at_ms: int | None
    value: T | None
    reason: AlignReason
    source_fingerprint: str


@dataclass(frozen=True)
class EventsView:
    name: str
    timeframe: Timeframe
    source_fingerprint: str
    events: tuple[Any, ...]  # only those knowable by the decision time, original order and timestamps


@dataclass(frozen=True)
class MarketContext:
    exchange: str
    symbol: str
    timeframe: Timeframe
    as_of_ms: int
    decision_candle_open_ms: int
    decision_time_ms: int
    lower: Series
    higher: Series | None
    indicators: tuple[Observation[float], ...]
    trends: tuple[Observation[Trend], ...]
    regimes: tuple[Observation[VolRegime], ...]
    events: tuple[EventsView, ...]
    source_fingerprints: tuple[tuple[str, str], ...]  # (timeframe text, series fingerprint), sorted

    def indicator(self, name: str, timeframe: Timeframe) -> Observation[float]:
        return _find(self.indicators, name, timeframe)

    def trend(self, timeframe: Timeframe) -> Observation[Trend]:
        return _find(self.trends, "trend", timeframe)

    def regime(self, timeframe: Timeframe) -> Observation[VolRegime]:
        return _find(self.regimes, "volatility_regime", timeframe)

    def events_of(self, name: str, timeframe: Timeframe) -> EventsView:
        for view in self.events:
            if view.name == name and view.timeframe == timeframe:
                return view
        raise InvalidContext(f"no event stream {name} on {timeframe.value} in this context")


def _find[T](items: tuple[Observation[T], ...], name: str, timeframe: Timeframe) -> Observation[T]:
    for item in items:
        if item.name == name and item.timeframe == timeframe:
            return item
    raise InvalidContext(f"{name} on {timeframe.value} was not supplied to this context")


def _check_unique(keys: list[tuple[str, Timeframe]], what: str) -> None:
    if len(set(keys)) != len(keys):
        raise InvalidContext(f"duplicate {what} supplied")


def _lower_observation[T](name: str, series: Series, source_open: tuple[int, ...], source_tf: Timeframe,
                          fingerprint: str, value: T | None, undefined: bool) -> Observation[T]:
    if fingerprint != series.fingerprint or source_open != series.open_time_ms or source_tf != series.timeframe:
        raise InvalidContext(f"{name} was not computed on the supplied {series.timeframe.value} series")
    return Observation(name, series.timeframe, series.open_time_ms[-1], series.available_at_ms[-1],
                       None if undefined else value, AlignReason.WARMUP if undefined else AlignReason.OK,
                       series.fingerprint)


def build_context(lower: TimeframeInputs, higher: TimeframeInputs | None = None, *, as_of_ms: int) -> MarketContext:
    if isinstance(as_of_ms, bool) or not isinstance(as_of_ms, int) or as_of_ms < 0:
        raise InvalidContext("as_of_ms must be a non-negative integer supplied by the caller (trusted exchange time)")
    low = lower.series
    if len(low) == 0:
        raise InvalidContext("the lower series is empty")
    decision_open, decision_time = low.open_time_ms[-1], low.available_at_ms[-1]
    if decision_time > as_of_ms:
        raise InvalidContext("the decision candle is not yet available at as_of_ms")
    if higher is not None and higher.series.timeframe.duration_ms <= low.timeframe.duration_ms:
        raise InvalidContext("the higher timeframe must be strictly longer than the lower timeframe")
    try:
        indicators: list[Observation[float]] = []
        trends: list[Observation[Trend]] = []
        regimes: list[Observation[VolRegime]] = []
        views: list[EventsView] = []

        for ind in lower.indicators:
            v = ind.values[-1] if len(ind.values) else None
            indicators.append(_lower_observation(f"{ind.name}_{ind.period}", low, ind.open_time_ms, ind.timeframe,
                                                 ind.source_fingerprint, v, v is None))
        if lower.trend is not None:
            t = lower.trend.trends[-1]
            trends.append(_lower_observation("trend", low, lower.trend.open_time_ms, lower.trend.timeframe,
                                             lower.trend.source_fingerprint, t, t is Trend.UNDEFINED))
        if lower.regime is not None:
            r = lower.regime.regimes[-1]
            regimes.append(_lower_observation("volatility_regime", low, lower.regime.open_time_ms,
                                              lower.regime.timeframe, lower.regime.source_fingerprint, r,
                                              r is VolRegime.UNDEFINED))
        for stream in lower.event_streams:
            views.append(_view(stream, low, decision_time))

        if higher is not None:
            high = higher.series
            for ind in higher.indicators:
                row = align(low, high, ind).rows[-1]
                indicators.append(Observation(f"{ind.name}_{ind.period}", high.timeframe, row.htf_open_ms,
                                              row.htf_available_at_ms, row.value, row.reason, high.fingerprint))
            if higher.trend is not None:
                trow = align_trend(low, high, higher.trend).rows[-1]
                trends.append(Observation("trend", high.timeframe, trow.htf_open_ms, trow.htf_available_at_ms,
                                          trow.value, trow.reason, high.fingerprint))
            if higher.regime is not None:
                rrow = align_regime(low, high, higher.regime).rows[-1]
                regimes.append(Observation("volatility_regime", high.timeframe, rrow.htf_open_ms,
                                           rrow.htf_available_at_ms, rrow.value, rrow.reason, high.fingerprint))
            for stream in higher.event_streams:
                views.append(_view(stream, high, decision_time))
            if (low.exchange, low.symbol) != (high.exchange, high.symbol) or low.settle_ms != high.settle_ms:
                raise InvalidContext("lower and higher series must share exchange, symbol and settle margin")
    except AnalyticsError as exc:
        raise InvalidContext(str(exc)) from exc

    _check_unique([(o.name, o.timeframe) for o in indicators], "indicators")
    _check_unique([("trend", o.timeframe) for o in trends], "trends")
    _check_unique([("regime", o.timeframe) for o in regimes], "regimes")
    _check_unique([(v.name, v.timeframe) for v in views], "event streams")
    fingerprints = [(low.timeframe.value, low.fingerprint)]
    if higher is not None:
        fingerprints.append((higher.series.timeframe.value, higher.series.fingerprint))
    return MarketContext(
        exchange=str(low.exchange), symbol=low.symbol, timeframe=low.timeframe, as_of_ms=as_of_ms,
        decision_candle_open_ms=decision_open, decision_time_ms=decision_time, lower=low,
        higher=None if higher is None else higher.series, indicators=tuple(indicators), trends=tuple(trends),
        regimes=tuple(regimes), events=tuple(views), source_fingerprints=tuple(sorted(fingerprints)))


def _view(stream: EventStream, series: Series, decision_time_ms: int) -> EventsView:
    if stream.timeframe != series.timeframe or stream.source_fingerprint != series.fingerprint:
        raise InvalidContext(
            f"event stream {stream.name} was not computed on the supplied {series.timeframe.value} series")
    if not isinstance(stream.events, tuple):
        raise InvalidContext(f"event stream {stream.name} must be a tuple")
    known = events_known_at(stream.events, decision_time_ms)
    return EventsView(stream.name, stream.timeframe, stream.source_fingerprint, known)


__all__ = ["EventStream", "EventsView", "MarketContext", "Observation", "TimeframeInputs", "build_context"]
