"""Trend-following research baseline (M4.4). LONG only, a research strategy with no proven edge. All defaults are
provisional research values, not tuned or validated.

Conditions on the latest CLOSED lower-timeframe candle (the decision candle of the MarketContext):
  EMA(fast) > EMA(slow)  |  RSI in [rsi_lower, rsi_upper]  |  confirmed structure trend is UP  |  ATR > 0
and, when `require_higher_timeframe` is set, the aligned higher-timeframe trend must be UP and available. A higher
timeframe that is present but not required is evidence (supports, contradicts or neutral) but never a gate.
A failed condition gives NoSignal with the contradicting evidence attached; it is never hidden. The remaining evidence
is scored by the M4.3 category model and must reach `min_score`.

Levels (Decimal; reference entry = latest close, ATR = the aligned ATR value):
  entry zone = close -/+ atr * entry_width_atr / 2;  stop = close - atr * atr_stop_multiple;
  target = close + reward_risk * (close - stop);  risk_reward = reward_risk, measured from the reference entry (the zone
  edges give a slightly different ratio). No tick rounding or sizing here: that belongs to the risk layer.
Float to Decimal conversion: `Decimal(repr(x))`, the shortest decimal that round-trips the analytics float. The Series
holds floats converted once from the stored Decimals, so a candle price with more than 15 significant digits may differ
from its original in the last digit; the levels are proposals, not fills.

The signal expires `expiry_bars` lower-timeframe candles after the decision time. A context whose as_of_ms is more than
`max_context_age_bars` candles after the decision time is STALE. No clock, database, network or portfolio access.
"""
from dataclasses import dataclass
from decimal import Decimal, localcontext

from tradeplat.analytics.indicators.atr import atr
from tradeplat.analytics.indicators.moving_average import ema
from tradeplat.analytics.indicators.rsi import rsi
from tradeplat.analytics.mtf import AlignReason
from tradeplat.analytics.series import Series
from tradeplat.analytics.structure import Trend, trend
from tradeplat.analytics.volatility import volatility_regime
from tradeplat.core.schemas import Regime
from tradeplat.strategies.base import PositionParameters, StrategyMetadata
from tradeplat.strategies.config import StrategyConfig, check_finite, check_period
from tradeplat.strategies.context import MarketContext, Observation, TimeframeInputs
from tradeplat.strategies.contract import Evidence, EvidenceCategory, NoSignal, NoSignalReason, Signal, Stance
from tradeplat.strategies.errors import InvalidConfig, InvalidContext, InvalidSignal
from tradeplat.strategies.explanations import Explanation, build_explanation
from tradeplat.strategies.scoring import DEFAULT_WEIGHTS, ScoringConfig, map_regime, score_evidence

STRATEGY_ID = "trend_following"
_REASON_ORDER = tuple(NoSignalReason)


@dataclass(frozen=True)
class TrendFollowingConfig(StrategyConfig):
    ema_fast: int = 20
    ema_slow: int = 50
    rsi_period: int = 14
    rsi_lower: float = 50.0
    rsi_upper: float = 70.0
    atr_period: int = 14
    atr_stop_multiple: float = 2.0
    reward_risk: float = 2.0
    entry_width_atr: float = 0.25
    min_score: float = 0.70
    expiry_bars: int = 6
    max_context_age_bars: int = 2
    require_higher_timeframe: bool = False
    pivot_left: int = 2
    pivot_right: int = 2
    weights: tuple[tuple[str, float], ...] = DEFAULT_WEIGHTS

    def validate(self) -> None:
        super().validate()
        if self.strategy_id != STRATEGY_ID:
            raise InvalidConfig(f"strategy_id must be {STRATEGY_ID}")
        for name in ("ema_fast", "ema_slow", "rsi_period", "atr_period", "expiry_bars", "max_context_age_bars",
                     "pivot_left", "pivot_right"):
            check_period(getattr(self, name), name)
        if self.ema_fast >= self.ema_slow:
            raise InvalidConfig("ema_fast must be smaller than ema_slow")
        lower = check_finite(self.rsi_lower, "rsi_lower", minimum=0.0, maximum=100.0)
        upper = check_finite(self.rsi_upper, "rsi_upper", minimum=0.0, maximum=100.0)
        if lower >= upper:
            raise InvalidConfig("rsi_lower must be below rsi_upper")
        stop = check_finite(self.atr_stop_multiple, "atr_stop_multiple", positive=True)
        check_finite(self.reward_risk, "reward_risk", positive=True)
        width = check_finite(self.entry_width_atr, "entry_width_atr", positive=True)
        if width / 2 >= stop:
            raise InvalidConfig("the entry zone half-width must be smaller than the stop distance")
        check_finite(self.min_score, "min_score", minimum=0.0, maximum=1.0)
        if not isinstance(self.require_higher_timeframe, bool):
            raise InvalidConfig("require_higher_timeframe must be a bool")
        self.scoring()  # validates the weights

    def scoring(self) -> ScoringConfig:
        required = ("trend", "momentum", "structure", "volatility") + (
            ("higher_timeframe",) if self.require_higher_timeframe else ())
        return ScoringConfig(self.strategy_id, self.strategy_version, self.config_version, self.weights, required)


def build_inputs(series: Series, config: TrendFollowingConfig) -> TimeframeInputs:
    """The analytics this strategy reads, computed on `series` (use for both the lower and the higher timeframe)."""
    return TimeframeInputs(
        series,
        indicators=(ema(series, config.ema_fast), ema(series, config.ema_slow), rsi(series, config.rsi_period),
                    atr(series, config.atr_period)),
        trend=trend(series, config.pivot_left, config.pivot_right),
        regime=volatility_regime(series, config.atr_period))


def _need[T](value: T | None) -> T:
    if value is None:
        raise InvalidContext("an observation that should have a value has none")
    return value


def _dec(x: float) -> Decimal:
    return Decimal(repr(x))


def risk_levels(close: float, atr_value: float, entry_width_atr: float, atr_stop_multiple: float,
                reward_risk: float) -> PositionParameters | None:
    """The fixed-R:R Decimal levels shared by the ATR-stop strategies; None when they are not valid."""
    with localcontext() as ctx:
        ctx.prec = 50
        c, a = _dec(close), _dec(atr_value)
        half = a * _dec(entry_width_atr) / 2
        stop = c - a * _dec(atr_stop_multiple)
        target = c + _dec(reward_risk) * (c - stop)
        low, high, rr = c - half, c + half, _dec(reward_risk)
        if not (a > 0 and 0 < stop < low <= high < target) or target - c != rr * (c - stop):
            return None
        return PositionParameters(low, high, stop, (target,), rr)


def _levels(close: float, atr_value: float, config: TrendFollowingConfig) -> PositionParameters | None:
    return risk_levels(close, atr_value, config.entry_width_atr, config.atr_stop_multiple, config.reward_risk)


@dataclass(frozen=True)
class _Obs:
    ema_fast: Observation[float]
    ema_slow: Observation[float]
    rsi: Observation[float]
    atr: Observation[float]
    trend: Observation[Trend]
    regime: Observation | None  # type: ignore[type-arg]
    htf: Observation[Trend] | None


class TrendFollowing:
    strategy_id = STRATEGY_ID
    strategy_version = "1"

    def validate_config(self, config: StrategyConfig) -> None:
        self._config(config)

    def _config(self, config: StrategyConfig) -> TrendFollowingConfig:
        if not isinstance(config, TrendFollowingConfig):
            raise InvalidConfig("expected a TrendFollowingConfig")
        config.validate()
        if config.strategy_version != self.strategy_version:
            raise InvalidConfig(f"this strategy implements version {self.strategy_version}")
        return config

    def get_metadata(self) -> StrategyMetadata:
        return StrategyMetadata(self.strategy_id, self.strategy_version,
                                "Long-only EMA/RSI/structure/ATR trend-following research baseline (unproven)")

    def calculate_position_parameters(self, context: MarketContext, config: StrategyConfig) -> PositionParameters:
        config = self._config(config)
        try:
            a = context.indicator(f"atr_{config.atr_period}", context.timeframe).value
        except InvalidContext as exc:
            raise InvalidSignal(str(exc)) from exc
        levels = None if a is None else _levels(context.lower.close[-1], a, config)
        if levels is None:
            raise InvalidSignal("the proposed levels are invalid for this context")
        return levels

    # ---- evaluation ----

    def _no(self, context: MarketContext, reasons: set[NoSignalReason],
            evidence: tuple[Evidence, ...] = ()) -> NoSignal:
        ordered = tuple(r for r in _REASON_ORDER if r in reasons)
        return NoSignal(self.strategy_id, self.strategy_version, context.exchange, context.symbol, context.timeframe,
                        context.decision_candle_open_ms, context.decision_time_ms, ordered, evidence)

    def _observe(self, context: MarketContext, config: TrendFollowingConfig) -> _Obs | None:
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
            return _Obs(context.indicator(f"ema_{config.ema_fast}", tf),
                        context.indicator(f"ema_{config.ema_slow}", tf),
                        context.indicator(f"rsi_{config.rsi_period}", tf),
                        context.indicator(f"atr_{config.atr_period}", tf), context.trend(tf), regime, htf)
        except InvalidContext:
            return None

    def _evidence(self, context: MarketContext, config: TrendFollowingConfig, o: _Obs) -> tuple[Evidence, ...]:
        tf, op, at = context.timeframe, context.decision_candle_open_ms, context.decision_time_ms
        ema_f, ema_s, rsi_v = _need(o.ema_fast.value), _need(o.ema_slow.value), _need(o.rsi.value)
        atr_v, trend_v = _need(o.atr.value), _need(o.trend.value)

        def ev(cat: EvidenceCategory, name: str, value: float | str, ok: bool, text: str) -> Evidence:
            return Evidence(cat, name, value, tf, op, at, Stance.SUPPORTS if ok else Stance.CONTRADICTS, text)

        diff = ema_f - ema_s
        items = [
            ev(EvidenceCategory.TREND, "ema_alignment", diff, diff > 0,
               f"EMA{config.ema_fast} minus EMA{config.ema_slow} is {diff:.8g}"),
            ev(EvidenceCategory.MOMENTUM, "rsi", rsi_v, config.rsi_lower <= rsi_v <= config.rsi_upper,
               f"RSI{config.rsi_period} is {rsi_v:.4g}; accepted {config.rsi_lower:g} to {config.rsi_upper:g}"),
            ev(EvidenceCategory.STRUCTURE, "confirmed_trend", trend_v.value, trend_v is Trend.UP,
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

    def _decide(self, context: MarketContext, config: TrendFollowingConfig) \
            -> tuple[NoSignal | None, _Obs | None, tuple[Evidence, ...]]:
        if context.as_of_ms - context.decision_time_ms > config.max_context_age_bars * context.timeframe.duration_ms:
            return self._no(context, {NoSignalReason.STALE}), None, ()
        o = self._observe(context, config)
        if o is None:
            return self._no(context, {NoSignalReason.UNKNOWN_CONTEXT}), None, ()
        reasons: set[NoSignalReason] = set()
        if any(x.reason is not AlignReason.OK for x in (o.ema_fast, o.ema_slow, o.rsi, o.atr, o.trend)):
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
        if by["ema_alignment"].stance is Stance.CONTRADICTS or by["rsi"].stance is Stance.CONTRADICTS:
            reasons.add(NoSignalReason.CONFLICT)
        if by["confirmed_trend"].stance is Stance.CONTRADICTS:
            reasons.add(NoSignalReason.REGIME_FILTER)
        if by["atr"].stance is Stance.CONTRADICTS:
            reasons.add(NoSignalReason.INVALID_LEVELS)
        if config.require_higher_timeframe and by["htf_trend"].stance is not Stance.SUPPORTS:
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
        levels = _levels(context.lower.close[-1], _need(o.atr.value), config)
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
            confidence_score=result.score, market_regime=regime if regime is not None else Regime.UNKNOWN,
            indicator_evidence=tuple(e for e in supporting if e.category is not EvidenceCategory.STRUCTURE),
            structure_evidence=tuple(e for e in supporting if e.category is EvidenceCategory.STRUCTURE),
            contradicting_evidence=tuple(e for e in evidence if e.stance is Stance.CONTRADICTS),
            invalidation_conditions=self.invalidation_conditions(levels, config),
            expires_at_ms=context.decision_time_ms + config.expiry_bars * context.timeframe.duration_ms,
            source_fingerprints=context.source_fingerprints, data_timestamps=tuple(sorted(stamps.items())))

    def invalidation_conditions(self, levels: PositionParameters, config: TrendFollowingConfig) -> tuple[str, ...]:
        return (f"a close at or below the stop level {levels.stop_loss}",
                "the confirmed structure trend is no longer UP",
                f"EMA{config.ema_fast} falls to or below EMA{config.ema_slow}",
                f"the signal is older than {config.expiry_bars} candles")

    def explain(self, context: MarketContext, config: StrategyConfig) -> Explanation | None:
        """The M4.3 explanation of the evidence this strategy saw, or None when it could not gather any."""
        config = self._config(config)
        o = self._observe(context, config)
        if o is None or any(x.reason is not AlignReason.OK for x in (o.ema_fast, o.ema_slow, o.rsi, o.atr, o.trend)):
            return None
        evidence = self._evidence(context, config, o)
        result = score_evidence(config.scoring(), evidence, context.decision_time_ms)
        levels = _levels(context.lower.close[-1], o.atr.value, config) if o.atr.value is not None else None
        conditions = self.invalidation_conditions(levels, config) if levels is not None else (
            "the levels could not be computed for this context",)
        return build_explanation(result, evidence, context.decision_time_ms, conditions)
