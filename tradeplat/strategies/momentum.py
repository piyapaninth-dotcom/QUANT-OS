"""Momentum research baseline (M4.7). LONG only, a research strategy with no proven edge. All defaults are provisional
research values, not tuned or validated.

Gates on the latest CLOSED lower-timeframe candle:
  MACD histogram > 0 AND strictly greater than the histogram of the previous closed candle  |  RSI in
  [rsi_lower, rsi_upper]  |  relative volume >= min_relative_volume (equality passes)  |  ATR > 0  |  confirmed
  structure trend UP or RANGE (DOWN is a REGIME_FILTER refusal; UP and RANGE both count as supporting, only DOWN
  contradicts: a documented choice, so a RANGE market is not penalised for lacking a trend).
An optional higher timeframe is evidence only (UP supports, RANGE neutral, DOWN contradicts); when required it must be
available and not DOWN.

MACD: the MarketContext exposes only the decision row, so the histogram and the previous closed one are computed
here from the context's validated lower Series with the approved M3 `macd`. Both values must exist; a missing
previous value is WARMUP, never zero. MACD and RSI are both MOMENTUM evidence, so together they carry that
category's weight once.
Levels: the shared fixed-R:R Decimal levels of trend.py (entry = latest close, ATR stop, target at reward_risk times the
risk, no tick rounding or sizing). Expiry is `expiry_bars` after the decision time; a context older than
`max_context_age_bars` is STALE. No clock, database, network or portfolio access.
"""
from dataclasses import dataclass

from tradeplat.analytics.indicators.atr import atr
from tradeplat.analytics.indicators.macd import macd
from tradeplat.analytics.indicators.rsi import rsi
from tradeplat.analytics.mtf import AlignReason
from tradeplat.analytics.series import Series
from tradeplat.analytics.structure import Trend, trend
from tradeplat.analytics.volatility import volatility_regime
from tradeplat.analytics.volume import relative_volume
from tradeplat.strategies.base import PositionParameters, StrategyMetadata
from tradeplat.strategies.config import StrategyConfig, check_finite, check_period
from tradeplat.strategies.context import MarketContext, Observation, TimeframeInputs
from tradeplat.strategies.contract import Evidence, EvidenceCategory, NoSignal, NoSignalReason, Signal, Stance
from tradeplat.strategies.errors import InvalidConfig, InvalidContext, InvalidSignal
from tradeplat.strategies.explanations import Explanation, build_explanation
from tradeplat.strategies.numeric import need
from tradeplat.strategies.scoring import DEFAULT_WEIGHTS, ScoringConfig, map_regime, score_evidence
from tradeplat.strategies.trend import risk_levels

STRATEGY_ID = "momentum"
_REASON_ORDER = tuple(NoSignalReason)
_CORE = ("momentum", "structure", "volume", "volatility")


@dataclass(frozen=True)
class MomentumConfig(StrategyConfig):
    macd_fast: int = 12
    macd_slow: int = 26
    macd_signal: int = 9
    rsi_period: int = 14
    rsi_lower: float = 55.0
    rsi_upper: float = 75.0
    rvol_period: int = 20
    min_relative_volume: float = 1.2
    atr_period: int = 14
    atr_stop_multiple: float = 2.0
    reward_risk: float = 2.0
    entry_width_atr: float = 0.25
    min_score: float = 0.60
    expiry_bars: int = 3
    max_context_age_bars: int = 2
    require_higher_timeframe: bool = False
    pivot_left: int = 2
    pivot_right: int = 2
    weights: tuple[tuple[str, float], ...] = DEFAULT_WEIGHTS

    def validate(self) -> None:
        super().validate()
        if self.strategy_id != STRATEGY_ID:
            raise InvalidConfig(f"strategy_id must be {STRATEGY_ID}")
        for name in ("macd_fast", "macd_slow", "macd_signal", "rsi_period", "rvol_period", "atr_period",
                     "expiry_bars", "max_context_age_bars", "pivot_left", "pivot_right"):
            check_period(getattr(self, name), name)
        if self.macd_fast >= self.macd_slow:
            raise InvalidConfig("macd_fast must be smaller than macd_slow")
        lower = check_finite(self.rsi_lower, "rsi_lower", minimum=0.0, maximum=100.0)
        upper = check_finite(self.rsi_upper, "rsi_upper", minimum=0.0, maximum=100.0)
        if lower >= upper:
            raise InvalidConfig("rsi_lower must be below rsi_upper")
        check_finite(self.min_relative_volume, "min_relative_volume", positive=True)
        stop = check_finite(self.atr_stop_multiple, "atr_stop_multiple", positive=True)
        check_finite(self.reward_risk, "reward_risk", positive=True)
        width = check_finite(self.entry_width_atr, "entry_width_atr", positive=True)
        if width / 2 >= stop:
            raise InvalidConfig("the entry zone half-width must be smaller than the stop distance")
        check_finite(self.min_score, "min_score", minimum=0.0, maximum=1.0)
        if not isinstance(self.require_higher_timeframe, bool):
            raise InvalidConfig("require_higher_timeframe must be a bool")
        self.scoring()

    def scoring(self) -> ScoringConfig:
        required = _CORE + (("higher_timeframe",) if self.require_higher_timeframe else ())
        return ScoringConfig(self.strategy_id, self.strategy_version, self.config_version, self.weights, required)


def build_inputs(series: Series, config: MomentumConfig) -> TimeframeInputs:
    """RSI, relative volume, ATR, confirmed trend and volatility regime; the MACD is computed from the lower Series."""
    return TimeframeInputs(
        series,
        indicators=(rsi(series, config.rsi_period), relative_volume(series, config.rvol_period),
                    atr(series, config.atr_period)),
        trend=trend(series, config.pivot_left, config.pivot_right),
        regime=volatility_regime(series, config.atr_period))


@dataclass(frozen=True)
class _Obs:
    rsi: Observation[float]
    rvol: Observation[float]
    atr: Observation[float]
    trend: Observation[Trend]
    regime: Observation | None  # type: ignore[type-arg]
    htf: Observation[Trend] | None
    hist: float | None  # MACD histogram at the decision candle
    prev_hist: float | None  # ... and at the previous closed candle

    def lower_ones(self) -> tuple[Observation, ...]:  # type: ignore[type-arg]
        return self.rsi, self.rvol, self.atr, self.trend


class Momentum:
    strategy_id = STRATEGY_ID
    strategy_version = "1"

    def validate_config(self, config: StrategyConfig) -> None:
        self._config(config)

    def _config(self, config: StrategyConfig) -> MomentumConfig:
        if not isinstance(config, MomentumConfig):
            raise InvalidConfig("expected a MomentumConfig")
        config.validate()
        if config.strategy_version != self.strategy_version:
            raise InvalidConfig(f"this strategy implements version {self.strategy_version}")
        return config

    def get_metadata(self) -> StrategyMetadata:
        return StrategyMetadata(self.strategy_id, self.strategy_version,
                                "Long-only MACD/RSI/volume momentum research baseline (unproven)")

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
    def _levels(context: MarketContext, atr_value: float, config: MomentumConfig) -> PositionParameters | None:
        return risk_levels(context.lower.close[-1], atr_value, config.entry_width_atr, config.atr_stop_multiple,
                           config.reward_risk)

    def _no(self, context: MarketContext, reasons: set[NoSignalReason],
            evidence: tuple[Evidence, ...] = ()) -> NoSignal:
        ordered = tuple(r for r in _REASON_ORDER if r in reasons)
        return NoSignal(self.strategy_id, self.strategy_version, context.exchange, context.symbol, context.timeframe,
                        context.decision_candle_open_ms, context.decision_time_ms, ordered, evidence)

    def _observe(self, context: MarketContext, config: MomentumConfig) -> _Obs | None:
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
            values = macd(context.lower, config.macd_fast, config.macd_slow, config.macd_signal).histogram.values
            hist = values[-1]
            prev = values[-2] if len(values) >= 2 else None
            return _Obs(context.indicator(f"rsi_{config.rsi_period}", tf),
                        context.indicator(f"relative_volume_{config.rvol_period}", tf),
                        context.indicator(f"atr_{config.atr_period}", tf), context.trend(tf), regime, htf, hist, prev)
        except InvalidContext:
            return None

    def _evidence(self, context: MarketContext, config: MomentumConfig, o: _Obs) -> tuple[Evidence, ...]:
        tf, op, at = context.timeframe, context.decision_candle_open_ms, context.decision_time_ms
        hist, prev = need(o.hist), need(o.prev_hist)
        rsi_v, rvol, atr_v, trend_v = need(o.rsi.value), need(o.rvol.value), need(o.atr.value), need(o.trend.value)

        def ev(cat: EvidenceCategory, name: str, value: float | str, ok: bool, text: str) -> Evidence:
            return Evidence(cat, name, value, tf, op, at, Stance.SUPPORTS if ok else Stance.CONTRADICTS, text)

        items = [
            ev(EvidenceCategory.MOMENTUM, "macd_histogram", hist, hist > 0, f"MACD histogram is {hist:.8g}"),
            ev(EvidenceCategory.MOMENTUM, "macd_acceleration", hist - prev, hist > prev,
               f"MACD histogram {hist:.8g} versus {prev:.8g} one closed candle earlier"),
            ev(EvidenceCategory.MOMENTUM, "rsi", rsi_v, config.rsi_lower <= rsi_v <= config.rsi_upper,
               f"RSI{config.rsi_period} is {rsi_v:.4g}; accepted {config.rsi_lower:g} to {config.rsi_upper:g}"),
            ev(EvidenceCategory.VOLUME, "relative_volume", rvol, rvol >= config.min_relative_volume,
               f"relative volume {rvol:.4g}; required at least {config.min_relative_volume:g}"),
            ev(EvidenceCategory.STRUCTURE, "confirmed_trend", trend_v.value, trend_v is not Trend.DOWN,
               f"confirmed pivot structure is {trend_v.value}"),
            ev(EvidenceCategory.VOLATILITY, "atr", atr_v, atr_v > 0, f"ATR{config.atr_period} is {atr_v:.8g}"),
        ]
        h = o.htf
        if h is not None and h.reason is AlignReason.OK and h.value is not None \
                and h.source_candle_open_ms is not None and h.available_at_ms is not None:
            stance = {Trend.UP: Stance.SUPPORTS, Trend.DOWN: Stance.CONTRADICTS}.get(h.value, Stance.NEUTRAL)
            items.append(Evidence(EvidenceCategory.HIGHER_TIMEFRAME, "htf_trend", h.value.value, h.timeframe,
                                  h.source_candle_open_ms, h.available_at_ms, stance,
                                  f"{h.timeframe.value} confirmed trend is {h.value.value}"))
        return tuple(items)

    def _decide(self, context: MarketContext, config: MomentumConfig) \
            -> tuple[NoSignal | None, _Obs | None, tuple[Evidence, ...]]:
        if context.as_of_ms - context.decision_time_ms > config.max_context_age_bars * context.timeframe.duration_ms:
            return self._no(context, {NoSignalReason.STALE}), None, ()
        o = self._observe(context, config)
        if o is None:
            return self._no(context, {NoSignalReason.UNKNOWN_CONTEXT}), None, ()
        reasons: set[NoSignalReason] = set()
        if any(x.reason is not AlignReason.OK for x in o.lower_ones()) or o.hist is None or o.prev_hist is None:
            reasons.add(NoSignalReason.WARMUP)
        if config.require_higher_timeframe:
            if o.htf is None or o.htf.reason in (AlignReason.MISSING_HTF, AlignReason.NOT_YET_AVAILABLE):
                reasons.add(NoSignalReason.MISSING_HTF)
            elif o.htf.reason is AlignReason.WARMUP:
                reasons.add(NoSignalReason.WARMUP)
        if reasons:
            return self._no(context, reasons), None, ()
        evidence = self._evidence(context, config, o)
        by = {e.name: e for e in evidence}
        if any(by[n].stance is Stance.CONTRADICTS for n in ("macd_histogram", "macd_acceleration", "rsi",
                                                            "relative_volume")):
            reasons.add(NoSignalReason.CONFLICT)
        if by["confirmed_trend"].stance is Stance.CONTRADICTS:
            reasons.add(NoSignalReason.REGIME_FILTER)
        if by["atr"].stance is Stance.CONTRADICTS:
            reasons.add(NoSignalReason.INVALID_LEVELS)
        if config.require_higher_timeframe and by["htf_trend"].stance is Stance.CONTRADICTS:
            reasons.add(NoSignalReason.CONFLICT)
        if reasons:
            return self._no(context, reasons, evidence), o, evidence
        return None, o, evidence

    def evaluate(self, context: MarketContext, config: StrategyConfig) -> Signal | NoSignal:
        config = self._config(config)
        refusal, o, evidence = self._decide(context, config)
        if refusal is not None:
            return refusal
        if o is None:
            return self._no(context, {NoSignalReason.UNKNOWN_CONTEXT})
        result = score_evidence(config.scoring(), evidence, context.decision_time_ms)
        if result.score is None:
            return self._no(context, {NoSignalReason.UNKNOWN_CONTEXT}, evidence)
        if result.score < config.min_score:
            return self._no(context, {NoSignalReason.BELOW_THRESHOLD}, evidence)
        levels = self._levels(context, need(o.atr.value), config)
        if levels is None:
            return self._no(context, {NoSignalReason.INVALID_LEVELS}, evidence)
        supporting = [e for e in evidence if e.stance is Stance.SUPPORTS]
        stamps = {"decision_candle_open_ms": context.decision_candle_open_ms,
                  "decision_time_ms": context.decision_time_ms,
                  "previous_candle_open_ms": context.lower.open_time_ms[-2]}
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
            invalidation_conditions=self.invalidation_conditions(levels, config),
            expires_at_ms=context.decision_time_ms + config.expiry_bars * context.timeframe.duration_ms,
            source_fingerprints=context.source_fingerprints, data_timestamps=tuple(sorted(stamps.items())))

    def invalidation_conditions(self, levels: PositionParameters, config: MomentumConfig) -> tuple[str, ...]:
        return (f"a close at or below the stop level {levels.stop_loss}",
                "the MACD histogram turns negative or stops increasing",
                "the confirmed structure trend turns DOWN",
                f"the signal is older than {config.expiry_bars} candles")

    def explain(self, context: MarketContext, config: StrategyConfig) -> Explanation | None:
        config = self._config(config)
        o = self._observe(context, config)
        if o is None or any(x.reason is not AlignReason.OK for x in o.lower_ones()) or o.hist is None \
                or o.prev_hist is None:
            return None
        evidence = self._evidence(context, config, o)
        result = score_evidence(config.scoring(), evidence, context.decision_time_ms)
        levels = self._levels(context, need(o.atr.value), config)
        conditions = self.invalidation_conditions(levels, config) if levels is not None else (
            "the levels could not be computed for this context",)
        return build_explanation(result, evidence, context.decision_time_ms, conditions)
