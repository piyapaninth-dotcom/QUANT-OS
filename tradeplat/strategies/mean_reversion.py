"""Mean-reversion research baseline (M4.5). LONG only, a research strategy with no proven edge. All defaults are
provisional research values, not tuned or validated.

Idea: in a confirmed RANGE, a close below the lower Bollinger band with an oversold RSI may revert toward the middle.
Gates on the latest CLOSED lower-timeframe candle: confirmed structure trend is RANGE (UP or DOWN is a REGIME_FILTER
refusal), close strictly below the lower band, RSI below `rsi_max`, ATR > 0. A higher timeframe that is present is
evidence (UP supports, RANGE neutral, DOWN contradicts); when required it must be available and not DOWN. Failed
conditions give NoSignal carrying the evidence gathered, never a hidden contradiction.

Levels (Decimal; reference entry = latest close): entry zone = close -/+ atr * entry_width_atr / 2;
stop = close - atr * atr_stop_multiple; target = the Bollinger middle band (never moved to improve the ratio);
risk_reward = (target - close) / (close - stop), computed at 50 significant digits and required >= min_risk_reward.
A target at or below the entry zone, or a ratio below the minimum, is INVALID_LEVELS. No tick rounding or sizing.
Float to Decimal uses Decimal(repr(x)) (see trend.py for its limit). The signal expires `expiry_bars` candles after
the decision time; a context older than `max_context_age_bars` candles is STALE. No clock, database, network or
portfolio access.
"""
from dataclasses import dataclass
from decimal import localcontext

from tradeplat.analytics.indicators.atr import atr
from tradeplat.analytics.indicators.bollinger import bollinger
from tradeplat.analytics.indicators.rsi import rsi
from tradeplat.analytics.mtf import AlignReason
from tradeplat.analytics.series import Series
from tradeplat.analytics.structure import Trend, trend
from tradeplat.analytics.volatility import volatility_regime
from tradeplat.strategies.base import PositionParameters, StrategyMetadata
from tradeplat.strategies.config import StrategyConfig, check_finite, check_period
from tradeplat.strategies.context import MarketContext, Observation, TimeframeInputs
from tradeplat.strategies.contract import Evidence, EvidenceCategory, NoSignal, NoSignalReason, Signal, Stance
from tradeplat.strategies.errors import InvalidConfig, InvalidContext, InvalidSignal
from tradeplat.strategies.explanations import Explanation, build_explanation
from tradeplat.strategies.scoring import DEFAULT_WEIGHTS, ScoringConfig, map_regime, score_evidence
from tradeplat.strategies.trend import _dec, _need

STRATEGY_ID = "mean_reversion"
_REASON_ORDER = tuple(NoSignalReason)
_CORE = ("trend", "momentum", "structure", "volatility")


@dataclass(frozen=True)
class MeanReversionConfig(StrategyConfig):
    bb_period: int = 20
    bb_multiplier: float = 2.0
    rsi_period: int = 14
    rsi_max: float = 35.0
    atr_period: int = 14
    atr_stop_multiple: float = 1.5
    entry_width_atr: float = 0.25
    min_risk_reward: float = 1.0
    min_score: float = 0.60
    expiry_bars: int = 4
    max_context_age_bars: int = 2
    require_higher_timeframe: bool = False
    pivot_left: int = 2
    pivot_right: int = 2
    weights: tuple[tuple[str, float], ...] = DEFAULT_WEIGHTS

    def validate(self) -> None:
        super().validate()
        if self.strategy_id != STRATEGY_ID:
            raise InvalidConfig(f"strategy_id must be {STRATEGY_ID}")
        for name in ("bb_period", "rsi_period", "atr_period", "expiry_bars", "max_context_age_bars", "pivot_left",
                     "pivot_right"):
            check_period(getattr(self, name), name)
        check_finite(self.bb_multiplier, "bb_multiplier", positive=True)
        check_finite(self.rsi_max, "rsi_max", minimum=0.0, maximum=100.0, positive=True)
        stop = check_finite(self.atr_stop_multiple, "atr_stop_multiple", positive=True)
        width = check_finite(self.entry_width_atr, "entry_width_atr", positive=True)
        if width / 2 >= stop:
            raise InvalidConfig("the entry zone half-width must be smaller than the stop distance")
        check_finite(self.min_risk_reward, "min_risk_reward", positive=True)
        check_finite(self.min_score, "min_score", minimum=0.0, maximum=1.0)
        if not isinstance(self.require_higher_timeframe, bool):
            raise InvalidConfig("require_higher_timeframe must be a bool")
        self.scoring()

    def scoring(self) -> ScoringConfig:
        required = _CORE + (("higher_timeframe",) if self.require_higher_timeframe else ())
        return ScoringConfig(self.strategy_id, self.strategy_version, self.config_version, self.weights, required)


def build_inputs(series: Series, config: MeanReversionConfig) -> TimeframeInputs:
    bands = bollinger(series, config.bb_period, config.bb_multiplier)
    return TimeframeInputs(
        series, indicators=(bands.middle, bands.lower, rsi(series, config.rsi_period), atr(series, config.atr_period)),
        trend=trend(series, config.pivot_left, config.pivot_right),
        regime=volatility_regime(series, config.atr_period))


def _levels(close: float, atr_value: float, middle: float, config: MeanReversionConfig) -> PositionParameters | None:
    with localcontext() as ctx:
        ctx.prec = 50
        c, a, target = _dec(close), _dec(atr_value), _dec(middle)
        half = a * _dec(config.entry_width_atr) / 2
        stop = c - a * _dec(config.atr_stop_multiple)
        low, high = c - half, c + half
        if not (a > 0 and 0 < stop < low <= high < target):
            return None
        rr = (target - c) / (c - stop)
        if rr < _dec(config.min_risk_reward):
            return None
        return PositionParameters(low, high, stop, (target,), rr)


@dataclass(frozen=True)
class _Obs:
    middle: Observation[float]
    lower: Observation[float]
    rsi: Observation[float]
    atr: Observation[float]
    trend: Observation[Trend]
    regime: Observation | None  # type: ignore[type-arg]
    htf: Observation[Trend] | None

    def lower_ones(self) -> tuple[Observation, ...]:  # type: ignore[type-arg]
        return self.middle, self.lower, self.rsi, self.atr, self.trend


class MeanReversion:
    strategy_id = STRATEGY_ID
    strategy_version = "1"

    def validate_config(self, config: StrategyConfig) -> None:
        self._config(config)

    def _config(self, config: StrategyConfig) -> MeanReversionConfig:
        if not isinstance(config, MeanReversionConfig):
            raise InvalidConfig("expected a MeanReversionConfig")
        config.validate()
        if config.strategy_version != self.strategy_version:
            raise InvalidConfig(f"this strategy implements version {self.strategy_version}")
        return config

    def get_metadata(self) -> StrategyMetadata:
        return StrategyMetadata(self.strategy_id, self.strategy_version,
                                "Long-only Bollinger/RSI mean-reversion baseline for confirmed ranges (unproven)")

    def calculate_position_parameters(self, context: MarketContext, config: StrategyConfig) -> PositionParameters:
        config = self._config(config)
        o = self._observe(context, config)
        levels = None
        if o is not None and o.atr.value is not None and o.middle.value is not None:
            levels = _levels(context.lower.close[-1], o.atr.value, o.middle.value, config)
        if levels is None:
            raise InvalidSignal("the proposed levels are invalid for this context")
        return levels

    def _no(self, context: MarketContext, reasons: set[NoSignalReason],
            evidence: tuple[Evidence, ...] = ()) -> NoSignal:
        ordered = tuple(r for r in _REASON_ORDER if r in reasons)
        return NoSignal(self.strategy_id, self.strategy_version, context.exchange, context.symbol, context.timeframe,
                        context.decision_candle_open_ms, context.decision_time_ms, ordered, evidence)

    def _observe(self, context: MarketContext, config: MeanReversionConfig) -> _Obs | None:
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
            p = config.bb_period
            return _Obs(context.indicator(f"bb_middle_{p}", tf), context.indicator(f"bb_lower_{p}", tf),
                        context.indicator(f"rsi_{config.rsi_period}", tf),
                        context.indicator(f"atr_{config.atr_period}", tf), context.trend(tf), regime, htf)
        except InvalidContext:
            return None

    def _evidence(self, context: MarketContext, config: MeanReversionConfig, o: _Obs) -> tuple[Evidence, ...]:
        tf, op, at = context.timeframe, context.decision_candle_open_ms, context.decision_time_ms
        lower_band, rsi_v, atr_v, trend_v = _need(o.lower.value), _need(o.rsi.value), _need(o.atr.value), \
            _need(o.trend.value)
        close = context.lower.close[-1]

        def ev(cat: EvidenceCategory, name: str, value: float | str, ok: bool, text: str) -> Evidence:
            return Evidence(cat, name, value, tf, op, at, Stance.SUPPORTS if ok else Stance.CONTRADICTS, text)

        items = [
            ev(EvidenceCategory.TREND, "bollinger_deviation", lower_band - close, close < lower_band,
               f"close {close:.8g} versus lower band {lower_band:.8g}"),
            ev(EvidenceCategory.MOMENTUM, "rsi", rsi_v, rsi_v < config.rsi_max,
               f"RSI{config.rsi_period} is {rsi_v:.4g}; oversold below {config.rsi_max:g}"),
            ev(EvidenceCategory.STRUCTURE, "confirmed_range", trend_v.value, trend_v is Trend.RANGE,
               f"confirmed pivot structure is {trend_v.value}; a range is required"),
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

    def _decide(self, context: MarketContext, config: MeanReversionConfig) \
            -> tuple[NoSignal | None, _Obs | None, tuple[Evidence, ...]]:
        if context.as_of_ms - context.decision_time_ms > config.max_context_age_bars * context.timeframe.duration_ms:
            return self._no(context, {NoSignalReason.STALE}), None, ()
        o = self._observe(context, config)
        if o is None:
            return self._no(context, {NoSignalReason.UNKNOWN_CONTEXT}), None, ()
        reasons: set[NoSignalReason] = set()
        if any(x.reason is not AlignReason.OK for x in o.lower_ones()):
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
        if by["confirmed_range"].stance is Stance.CONTRADICTS:
            reasons.add(NoSignalReason.REGIME_FILTER)
        if by["bollinger_deviation"].stance is Stance.CONTRADICTS or by["rsi"].stance is Stance.CONTRADICTS:
            reasons.add(NoSignalReason.CONFLICT)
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
        levels = _levels(context.lower.close[-1], _need(o.atr.value), _need(o.middle.value), config)
        if levels is None:
            return self._no(context, {NoSignalReason.INVALID_LEVELS}, evidence)
        regime = map_regime(o.trend.value, o.regime.value if o.regime is not None else None)
        supporting = [e for e in evidence if e.stance is Stance.SUPPORTS]
        stamps = {"decision_candle_open_ms": context.decision_candle_open_ms,
                  "decision_time_ms": context.decision_time_ms}
        if o.htf is not None and o.htf.source_candle_open_ms is not None:
            stamps["htf_candle_open_ms"] = o.htf.source_candle_open_ms
        return Signal.create(
            strategy_id=self.strategy_id, strategy_version=self.strategy_version, config_hash=config.config_hash,
            exchange=context.exchange, symbol=context.symbol, timeframe=context.timeframe,
            decision_candle_open_ms=context.decision_candle_open_ms, decision_time_ms=context.decision_time_ms,
            entry_zone_low=levels.entry_zone_low, entry_zone_high=levels.entry_zone_high,
            stop_loss=levels.stop_loss, take_profit_levels=levels.take_profit_levels, risk_reward=levels.risk_reward,
            confidence_score=result.score, market_regime=regime,
            indicator_evidence=tuple(e for e in supporting if e.category is not EvidenceCategory.STRUCTURE),
            structure_evidence=tuple(e for e in supporting if e.category is EvidenceCategory.STRUCTURE),
            contradicting_evidence=tuple(e for e in evidence if e.stance is Stance.CONTRADICTS),
            invalidation_conditions=self.invalidation_conditions(levels, config),
            expires_at_ms=context.decision_time_ms + config.expiry_bars * context.timeframe.duration_ms,
            source_fingerprints=context.source_fingerprints, data_timestamps=tuple(sorted(stamps.items())))

    def invalidation_conditions(self, levels: PositionParameters, config: MeanReversionConfig) -> tuple[str, ...]:
        return (f"a close at or below the stop level {levels.stop_loss}",
                "the confirmed structure leaves RANGE (a trend or breakdown starts)",
                f"the signal is older than {config.expiry_bars} candles")

    def explain(self, context: MarketContext, config: StrategyConfig) -> Explanation | None:
        config = self._config(config)
        o = self._observe(context, config)
        if o is None or any(x.reason is not AlignReason.OK for x in o.lower_ones()):
            return None
        evidence = self._evidence(context, config, o)
        result = score_evidence(config.scoring(), evidence, context.decision_time_ms)
        levels = _levels(context.lower.close[-1], _need(o.atr.value), _need(o.middle.value), config)
        conditions = self.invalidation_conditions(levels, config) if levels is not None else (
            "the levels could not be computed for this context",)
        return build_explanation(result, evidence, context.decision_time_ms, conditions)
