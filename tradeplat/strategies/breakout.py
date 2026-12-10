"""Breakout research baseline (M4.6). LONG only, a research strategy with no proven edge. All defaults are
provisional research values, not tuned or validated.

Trigger: an M3 BREAKOUT event of a resistance zone that was already confirmed before the breakout candle (a close
beyond the zone's frozen boundary; wicks and an exact touch are not breakouts). The event is read from the context's
"breakout_events" stream, which only holds events known at the decision time, so a FAILED or CONFIRMED_CONTINUATION
outcome that happens on a LATER candle can never change an earlier decision; evaluated again after it, the same breakout
is refused (FAILED -> CONFLICT, resolved -> STALE).
The newest FRESH breakout without a terminal outcome is the candidate (a newer ENDED breakout never hides an older
live one; of two live setups the newer wins, the older stays tracked by its earlier lifecycle acceptance; two
live ones on the same candle are an ambiguous CONFLICT). It must be at most `max_breakout_age_bars` candles old
(STALE otherwise), UP (a fresh DOWN breakout is a CONFLICT), and without a known terminal outcome. Further gates on
the decision candle:
confirmed trend UP or RANGE (DOWN is a REGIME_FILTER refusal; both UP and RANGE count as supporting evidence, a
breakout out of a range being the thesis), relative volume >= `min_relative_volume` (equality passes), ATR > 0. An
optional higher timeframe is evidence only; when required it must be available and not DOWN.

Identity: the same breakout seen on the next candle is the same setup, so the signal carries
`logical_key = "breakout:up:<breakout open ms>:<zone origin pivot open ms>:<zone level>"` (Signal id v2): same
signal_id, different content fingerprint (a revision). De-duplication and not extending the life of a breakout signal
belong to the M4.8 lifecycle (lifecycle.py). Limit: the zone origin is the first pivot of the zone in the supplied
history; dropping OLD history from the front of the series can regroup pivots and change it, so the identity is
stable across prefixes and later candles, not across arbitrary head truncation.

Levels: the shared fixed-R:R Decimal levels of trend.py (entry = latest close, ATR stop, target at reward_risk times the
risk, exact at the reference entry, no tick rounding or sizing). Expiry is `expiry_bars` after the decision time.
No clock, database, network or portfolio access.
"""
from dataclasses import dataclass

from tradeplat.analytics.indicators.atr import atr
from tradeplat.analytics.mtf import AlignReason
from tradeplat.analytics.series import Series
from tradeplat.analytics.structure import (
    BreakoutEvent,
    BreakoutEventKind,
    Direction,
    Trend,
    ZoneEvent,
    breakout_events,
    trend,
    zone_events,
)
from tradeplat.analytics.volatility import volatility_regime
from tradeplat.analytics.volume import relative_volume
from tradeplat.strategies.base import PositionParameters, StrategyMetadata
from tradeplat.strategies.config import StrategyConfig, check_finite, check_period
from tradeplat.strategies.context import EventStream, MarketContext, Observation, TimeframeInputs
from tradeplat.strategies.contract import Evidence, EvidenceCategory, NoSignal, NoSignalReason, Signal, Stance
from tradeplat.strategies.errors import InvalidConfig, InvalidContext, InvalidSignal
from tradeplat.strategies.explanations import Explanation, build_explanation
from tradeplat.strategies.numeric import need
from tradeplat.strategies.scoring import DEFAULT_WEIGHTS, ScoringConfig, map_regime, score_evidence
from tradeplat.strategies.trend import risk_levels

STRATEGY_ID = "breakout"
STREAM = "breakout_events"
ZONE_STREAM = "zone_events"
_REASON_ORDER = tuple(NoSignalReason)
_CORE = ("trend", "structure", "volume", "volatility")


@dataclass(frozen=True)
class BreakoutConfig(StrategyConfig):
    rvol_period: int = 20
    min_relative_volume: float = 1.5
    atr_period: int = 14
    atr_stop_multiple: float = 2.0
    reward_risk: float = 2.0
    entry_width_atr: float = 0.25
    expiry_bars: int = 3
    max_context_age_bars: int = 2
    max_breakout_age_bars: int = 2
    min_score: float = 0.60
    require_higher_timeframe: bool = False
    pivot_left: int = 2
    pivot_right: int = 2
    zone_atr_period: int = 14
    zone_tolerance_atr: float = 0.5
    horizon: int = 5
    weights: tuple[tuple[str, float], ...] = DEFAULT_WEIGHTS

    def validate(self) -> None:
        super().validate()
        if self.strategy_id != STRATEGY_ID:
            raise InvalidConfig(f"strategy_id must be {STRATEGY_ID}")
        for name in ("rvol_period", "atr_period", "expiry_bars", "max_context_age_bars", "pivot_left", "pivot_right",
                     "zone_atr_period", "horizon"):
            check_period(getattr(self, name), name)
        if isinstance(self.max_breakout_age_bars, bool) or not isinstance(self.max_breakout_age_bars, int) \
                or self.max_breakout_age_bars < 0:
            raise InvalidConfig("max_breakout_age_bars must be an integer of zero or more")
        check_finite(self.min_relative_volume, "min_relative_volume", positive=True)
        stop = check_finite(self.atr_stop_multiple, "atr_stop_multiple", positive=True)
        check_finite(self.reward_risk, "reward_risk", positive=True)
        width = check_finite(self.entry_width_atr, "entry_width_atr", positive=True)
        if width / 2 >= stop:
            raise InvalidConfig("the entry zone half-width must be smaller than the stop distance")
        check_finite(self.zone_tolerance_atr, "zone_tolerance_atr", minimum=0.0)
        check_finite(self.min_score, "min_score", minimum=0.0, maximum=1.0)
        if not isinstance(self.require_higher_timeframe, bool):
            raise InvalidConfig("require_higher_timeframe must be a bool")
        self.scoring()

    def scoring(self) -> ScoringConfig:
        required = _CORE + (("higher_timeframe",) if self.require_higher_timeframe else ())
        return ScoringConfig(self.strategy_id, self.strategy_version, self.config_version, self.weights, required)


def build_inputs(series: Series, config: BreakoutConfig) -> TimeframeInputs:
    events = breakout_events(series, config.pivot_left, config.pivot_right, config.zone_atr_period,
                             config.zone_tolerance_atr, config.horizon)
    zones = zone_events(series, config.pivot_left, config.pivot_right, config.zone_atr_period,
                        config.zone_tolerance_atr)
    return TimeframeInputs(
        series, indicators=(relative_volume(series, config.rvol_period), atr(series, config.atr_period)),
        trend=trend(series, config.pivot_left, config.pivot_right),
        regime=volatility_regime(series, config.atr_period),
        event_streams=(EventStream(STREAM, series.timeframe, series.fingerprint, events),
                       EventStream(ZONE_STREAM, series.timeframe, series.fingerprint, zones)))


@dataclass(frozen=True)
class _Obs:
    rvol: Observation[float]
    atr: Observation[float]
    trend: Observation[Trend]
    regime: Observation | None  # type: ignore[type-arg]
    htf: Observation[Trend] | None
    events: tuple[BreakoutEvent, ...]
    zones: tuple[ZoneEvent, ...] = ()

    def lower_ones(self) -> tuple[Observation, ...]:  # type: ignore[type-arg]
        return self.rvol, self.atr, self.trend


class Breakout:
    strategy_id = STRATEGY_ID
    strategy_version = "1"

    def validate_config(self, config: StrategyConfig) -> None:
        self._config(config)

    def _config(self, config: StrategyConfig) -> BreakoutConfig:
        if not isinstance(config, BreakoutConfig):
            raise InvalidConfig("expected a BreakoutConfig")
        config.validate()
        if config.strategy_version != self.strategy_version:
            raise InvalidConfig(f"this strategy implements version {self.strategy_version}")
        return config

    def get_metadata(self) -> StrategyMetadata:
        return StrategyMetadata(self.strategy_id, self.strategy_version,
                                "Long-only confirmed-resistance breakout research baseline (unproven)")

    def calculate_position_parameters(self, context: MarketContext, config: StrategyConfig) -> PositionParameters:
        config = self._config(config)
        o = self._observe(context, config)
        levels = None
        if o is not None and o.atr.value is not None:
            levels = self._levels(context, o.atr.value, config)
        if levels is None:
            raise InvalidSignal("the proposed levels are invalid for this context")
        return levels

    @staticmethod
    def _levels(context: MarketContext, atr_value: float, config: BreakoutConfig) -> PositionParameters | None:
        return risk_levels(context.lower.close[-1], atr_value, config.entry_width_atr, config.atr_stop_multiple,
                           config.reward_risk)

    def _no(self, context: MarketContext, reasons: set[NoSignalReason],
            evidence: tuple[Evidence, ...] = ()) -> NoSignal:
        ordered = tuple(r for r in _REASON_ORDER if r in reasons)
        return NoSignal(self.strategy_id, self.strategy_version, context.exchange, context.symbol, context.timeframe,
                        context.decision_candle_open_ms, context.decision_time_ms, ordered, evidence)

    def _observe(self, context: MarketContext, config: BreakoutConfig) -> _Obs | None:
        tf = context.timeframe
        try:
            htf: Observation[Trend] | None = None
            if context.higher is not None:
                try:
                    htf = context.trend(context.higher.timeframe)
                except InvalidContext:
                    htf = None
            try:
                regime = context.regime(tf)
            except InvalidContext:
                regime = None
            stream = context.events_of(STREAM, tf)
            events = tuple(e for e in stream.events if isinstance(e, BreakoutEvent))
            zones = tuple(e for e in context.events_of(ZONE_STREAM, tf).events if isinstance(e, ZoneEvent))
            return _Obs(context.indicator(f"relative_volume_{config.rvol_period}", tf),
                        context.indicator(f"atr_{config.atr_period}", tf), context.trend(tf), regime, htf, events,
                        zones)
        except InvalidContext:
            return None

    def _age(self, context: MarketContext, event: BreakoutEvent) -> int:
        return (context.decision_candle_open_ms - event.open_time_ms) // context.timeframe.duration_ms

    def _evidence(self, context: MarketContext, config: BreakoutConfig, o: _Obs,
                  breakout: BreakoutEvent) -> tuple[Evidence, ...]:
        tf, op, at = context.timeframe, context.decision_candle_open_ms, context.decision_time_ms
        rvol, atr_v, trend_v = need(o.rvol.value), need(o.atr.value), need(o.trend.value)
        up = breakout.direction is Direction.UP

        def ev(cat: EvidenceCategory, name: str, value: float | str, stance: Stance, text: str) -> Evidence:
            return Evidence(cat, name, value, tf, op, at, stance, text)

        items = [
            Evidence(EvidenceCategory.STRUCTURE, "breakout_event", breakout.event_id, tf, breakout.open_time_ms,
                     breakout.available_at_ms, Stance.SUPPORTS if up else Stance.CONTRADICTS,
                     f"{breakout.direction.value} breakout of the zone at {breakout.level:.8g} "
                     f"(boundary {breakout.boundary:.8g}), event {breakout.event_id}"),
            ev(EvidenceCategory.VOLUME, "relative_volume", rvol,
               Stance.SUPPORTS if rvol >= config.min_relative_volume else Stance.CONTRADICTS,
               f"relative volume {rvol:.4g}; required at least {config.min_relative_volume:g}"),
            ev(EvidenceCategory.TREND, "confirmed_trend", trend_v.value,
               Stance.CONTRADICTS if trend_v is Trend.DOWN else Stance.SUPPORTS,
               f"confirmed pivot structure is {trend_v.value}"),
            ev(EvidenceCategory.VOLATILITY, "atr", atr_v, Stance.SUPPORTS if atr_v > 0 else Stance.CONTRADICTS,
               f"ATR{config.atr_period} is {atr_v:.8g}"),
        ]
        for outcome in o.events:
            if outcome.breakout_id == breakout.breakout_id and outcome.kind is not BreakoutEventKind.BREAKOUT:
                failed = outcome.kind is BreakoutEventKind.FAILED
                items.append(Evidence(EvidenceCategory.STRUCTURE, f"breakout_{outcome.kind.value}", outcome.event_id,
                                      tf, outcome.open_time_ms, outcome.available_at_ms,
                                      Stance.CONTRADICTS if failed else Stance.NEUTRAL,
                                      f"the breakout {outcome.breakout_id} ended as {outcome.kind.value}"))
        h = o.htf
        if h is not None and h.reason is AlignReason.OK and h.value is not None \
                and h.source_candle_open_ms is not None and h.available_at_ms is not None:
            stance = {Trend.UP: Stance.SUPPORTS, Trend.DOWN: Stance.CONTRADICTS}.get(h.value, Stance.NEUTRAL)
            items.append(Evidence(EvidenceCategory.HIGHER_TIMEFRAME, "htf_trend", h.value.value, h.timeframe,
                                  h.source_candle_open_ms, h.available_at_ms, stance,
                                  f"{h.timeframe.value} confirmed trend is {h.value.value}"))
        return tuple(items)

    def _candidate(self, context: MarketContext, config: BreakoutConfig,
                   o: _Obs) -> tuple[BreakoutEvent | None, set[NoSignalReason]]:
        breakouts = [e for e in o.events if e.kind is BreakoutEventKind.BREAKOUT]
        if not breakouts:
            return None, {NoSignalReason.NO_SETUP}
        fresh = [e for e in breakouts if self._age(context, e) <= config.max_breakout_age_bars]
        if not fresh:
            return None, {NoSignalReason.STALE}
        ended = {e.breakout_id for e in o.events if e.kind is not BreakoutEventKind.BREAKOUT}
        live = [e for e in fresh if e.breakout_id not in ended]
        pool = live or fresh  # a newer unrelated or ended breakout must not hide an older live setup
        newest = max(e.index for e in pool)
        top = [e for e in pool if e.index == newest]
        if len(top) > 1:
            return None, {NoSignalReason.CONFLICT}  # several simultaneous setups: ambiguous, refuse rather than pick
        return top[0], set()

    @staticmethod
    def _logical_key(o: _Obs, breakout: BreakoutEvent) -> str | None:
        """Breakout candle + the zone's origin pivot + its frozen level. Two zones at one level differ by origin pivot;
        a prefix of the series never changes it. Without the zone's origin the identity is unknown: no signal."""
        origins = [z.pivot_open_ms for z in o.zones if z.zone_id == breakout.zone_id]
        if not origins:
            return None
        return f"breakout:up:{breakout.open_time_ms}:{origins[0]}:{breakout.level!r}"

    def _decide(self, context: MarketContext, config: BreakoutConfig) \
            -> tuple[NoSignal | None, _Obs | None, BreakoutEvent | None, tuple[Evidence, ...]]:
        none: tuple[None, None, tuple[Evidence, ...]] = (None, None, ())
        if context.as_of_ms - context.decision_time_ms > config.max_context_age_bars * context.timeframe.duration_ms:
            return (self._no(context, {NoSignalReason.STALE}), *none)
        o = self._observe(context, config)
        if o is None:
            return (self._no(context, {NoSignalReason.UNKNOWN_CONTEXT}), *none)
        reasons: set[NoSignalReason] = set()
        if any(x.reason is not AlignReason.OK for x in o.lower_ones()):
            reasons.add(NoSignalReason.WARMUP)
        if config.require_higher_timeframe:
            if o.htf is None or o.htf.reason in (AlignReason.MISSING_HTF, AlignReason.NOT_YET_AVAILABLE):
                reasons.add(NoSignalReason.MISSING_HTF)
            elif o.htf.reason is AlignReason.WARMUP:
                reasons.add(NoSignalReason.WARMUP)
        if reasons:
            return (self._no(context, reasons), *none)
        breakout, reasons = self._candidate(context, config, o)
        if breakout is None:
            return (self._no(context, reasons), *none)
        evidence = self._evidence(context, config, o, breakout)
        by = {e.name: e for e in evidence}
        if by["breakout_event"].stance is Stance.CONTRADICTS:
            reasons.add(NoSignalReason.CONFLICT)  # a fresh DOWN breakout
        if "breakout_failed" in by:
            reasons.add(NoSignalReason.CONFLICT)
        if "breakout_confirmed_continuation" in by:
            reasons.add(NoSignalReason.STALE)  # the pending window is over: not a fresh setup
        if by["confirmed_trend"].stance is Stance.CONTRADICTS:
            reasons.add(NoSignalReason.REGIME_FILTER)
        if by["relative_volume"].stance is Stance.CONTRADICTS:
            reasons.add(NoSignalReason.CONFLICT)
        if by["atr"].stance is Stance.CONTRADICTS:
            reasons.add(NoSignalReason.INVALID_LEVELS)
        if config.require_higher_timeframe and by["htf_trend"].stance is Stance.CONTRADICTS:
            reasons.add(NoSignalReason.CONFLICT)
        if reasons:
            return self._no(context, reasons, evidence), o, breakout, evidence
        return None, o, breakout, evidence

    def evaluate(self, context: MarketContext, config: StrategyConfig) -> Signal | NoSignal:
        config = self._config(config)
        refusal, o, breakout, evidence = self._decide(context, config)
        if refusal is not None:
            return refusal
        if o is None or breakout is None:
            return self._no(context, {NoSignalReason.UNKNOWN_CONTEXT})
        result = score_evidence(config.scoring(), evidence, context.decision_time_ms)
        if result.score is None:
            return self._no(context, {NoSignalReason.UNKNOWN_CONTEXT}, evidence)
        if result.score < config.min_score:
            return self._no(context, {NoSignalReason.BELOW_THRESHOLD}, evidence)
        levels = self._levels(context, need(o.atr.value), config)
        if levels is None:
            return self._no(context, {NoSignalReason.INVALID_LEVELS}, evidence)
        key = self._logical_key(o, breakout)
        if key is None:
            return self._no(context, {NoSignalReason.UNKNOWN_CONTEXT}, evidence)
        supporting = [e for e in evidence if e.stance is Stance.SUPPORTS]
        stamps = {"decision_candle_open_ms": context.decision_candle_open_ms,
                  "decision_time_ms": context.decision_time_ms, "breakout_open_ms": breakout.open_time_ms,
                  "breakout_available_at_ms": breakout.available_at_ms}
        if o.htf is not None and o.htf.source_candle_open_ms is not None:
            stamps["htf_candle_open_ms"] = o.htf.source_candle_open_ms
        return Signal.create(
            strategy_id=self.strategy_id, strategy_version=self.strategy_version, config_hash=config.config_hash,
            exchange=context.exchange, symbol=context.symbol, timeframe=context.timeframe,
            decision_candle_open_ms=context.decision_candle_open_ms, decision_time_ms=context.decision_time_ms,
            entry_zone_low=levels.entry_zone_low, entry_zone_high=levels.entry_zone_high,
            stop_loss=levels.stop_loss, take_profit_levels=levels.take_profit_levels, risk_reward=levels.risk_reward,
            confidence_score=result.score,
            market_regime=map_regime(o.trend.value, o.regime.value if o.regime else None),
            indicator_evidence=tuple(e for e in supporting if e.category is not EvidenceCategory.STRUCTURE),
            structure_evidence=tuple(e for e in supporting if e.category is EvidenceCategory.STRUCTURE),
            contradicting_evidence=tuple(e for e in evidence if e.stance is Stance.CONTRADICTS),
            invalidation_conditions=self.invalidation_conditions(levels, breakout, config),
            expires_at_ms=context.decision_time_ms + config.expiry_bars * context.timeframe.duration_ms,
            source_fingerprints=context.source_fingerprints, data_timestamps=tuple(sorted(stamps.items())),
            logical_key=key)

    def invalidation_conditions(self, levels: PositionParameters, breakout: BreakoutEvent,
                                config: BreakoutConfig) -> tuple[str, ...]:
        return (f"a close back at or below the zone boundary {breakout.boundary:.8g} (a failed breakout)",
                f"a close at or below the stop level {levels.stop_loss}",
                "the confirmed structure trend turns DOWN",
                f"the signal is older than {config.expiry_bars} candles")

    def explain(self, context: MarketContext, config: StrategyConfig) -> Explanation | None:
        config = self._config(config)
        o = self._observe(context, config)
        if o is None or any(x.reason is not AlignReason.OK for x in o.lower_ones()):
            return None
        breakout, _ = self._candidate(context, config, o)
        if breakout is None:
            return None
        evidence = self._evidence(context, config, o, breakout)
        result = score_evidence(config.scoring(), evidence, context.decision_time_ms)
        levels = self._levels(context, need(o.atr.value), config)
        conditions = self.invalidation_conditions(levels, breakout, config) if levels is not None else (
            "the levels could not be computed for this context",)
        return build_explanation(result, evidence, context.decision_time_ms, conditions)
