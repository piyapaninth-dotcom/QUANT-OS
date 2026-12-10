"""Immutable strategy outputs (M4.1): Evidence, Signal and NoSignal.

A Signal is a DESCRIPTIVE research artifact. It is LONG only (D-011), carries Decimal price levels, an uncalibrated
confidence score (NOT a probability), and everything that supports or contradicts it, each item stamped with the time it
became knowable. `created_at_ms` equals `decision_time_ms` (derived from candle availability, never a wall clock).

Identity. `signal_id` is the SHA-256 of the logical decision (strategy id and version, config hash, exchange, symbol,
timeframe, decision candle, direction). A corrected candle may change the evidence or levels without changing that id;
`content_fingerprint` hashes every other field, so a changed decision is detectable and never overwrites silently.
Build signals with `Signal.create`, which computes both; the constructor re-verifies them.
"""
import math
import re
from dataclasses import dataclass
from decimal import Decimal, Inexact, localcontext
from enum import StrEnum
from typing import Any

from tradeplat.core.schemas import Regime
from tradeplat.core.timeframes import Timeframe
from tradeplat.strategies.canonical import sha256_hex
from tradeplat.strategies.errors import InvalidSignal

HEX64 = re.compile(r"^[0-9a-f]{64}$")


class Direction(StrEnum):
    LONG = "LONG"  # the only direction in v1: bearish or neutral conditions are NoSignal (M4 decision A)


class EvidenceCategory(StrEnum):
    TREND = "trend"
    MOMENTUM = "momentum"
    STRUCTURE = "structure"
    VOLUME = "volume"
    VOLATILITY = "volatility"
    HIGHER_TIMEFRAME = "higher_timeframe"


class Stance(StrEnum):
    SUPPORTS = "supports"
    CONTRADICTS = "contradicts"
    NEUTRAL = "neutral"


class NoSignalReason(StrEnum):
    WARMUP = "warmup"
    MISSING_HTF = "missing_htf"
    STALE = "stale"
    REGIME_FILTER = "regime_filter"
    CONFLICT = "conflict"
    BELOW_THRESHOLD = "below_threshold"
    INVALID_LEVELS = "invalid_levels"
    INSUFFICIENT_HISTORY = "insufficient_history"
    UNKNOWN_CONTEXT = "unknown_context"
    NO_SETUP = "no_setup"  # the strategy's trigger event is not present at all


def _text(value: object, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise InvalidSignal(f"{name} must be a non-empty string")
    return value


def _ms(value: object, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise InvalidSignal(f"{name} must be a non-negative integer (milliseconds)")
    return value


def _price(value: object, name: str) -> Decimal:
    if not isinstance(value, Decimal) or not value.is_finite() or value <= 0:
        raise InvalidSignal(f"{name} must be a finite positive Decimal")
    return value


def _check_risk_reward(stop: Decimal, low: Decimal, high: Decimal, target: Decimal, declared: Decimal) -> None:
    """The declared risk/reward must be reachable from SOME entry inside the zone:
    (T - H) / (H - S) <= R <= (T - L) / (L - S), both bounds inclusive.

    This is ZONE CONSISTENCY, not the risk/reward of an actual fill: where an order fills belongs to the paper
    execution layer. The reference entry (the last closed price) always lies inside the zone, so a strategy that
    declares its reference ratio passes. The caller has already established S < L <= H < T, so both denominators
    are positive and the comparison is done by multiplying them out: exact Decimal arithmetic, no division, no
    rounding, no float. A value that cannot be compared exactly is refused, never rounded or clamped."""
    try:
        with localcontext() as ctx:
            ctx.prec = 200
            ctx.traps[Inexact] = True
            consistent = (target - high) <= declared * (high - stop) and declared * (low - stop) <= (target - low)
    except ArithmeticError as exc:  # Inexact, Overflow, InvalidOperation: the numbers are not usable
        raise InvalidSignal("risk_reward cannot be checked exactly against the price levels") from exc
    if not consistent:
        raise InvalidSignal("risk_reward does not match the entry zone, stop and first target")


@dataclass(frozen=True)
class Evidence:
    category: EvidenceCategory
    name: str
    value: float | int | str | bool | None
    source_timeframe: Timeframe
    source_candle_open_ms: int
    available_at_ms: int
    stance: Stance
    explanation: str

    def __post_init__(self) -> None:
        if not isinstance(self.category, EvidenceCategory) or not isinstance(self.stance, Stance):
            raise InvalidSignal("evidence category and stance must be enum members")
        if not isinstance(self.source_timeframe, Timeframe):
            raise InvalidSignal("evidence source_timeframe must be a Timeframe")
        _text(self.name, "evidence name")
        _text(self.explanation, "evidence explanation")
        _ms(self.source_candle_open_ms, "evidence source_candle_open_ms")
        _ms(self.available_at_ms, "evidence available_at_ms")
        if self.available_at_ms < self.source_candle_open_ms + self.source_timeframe.duration_ms:
            raise InvalidSignal("evidence cannot be available before its source candle closed")
        if isinstance(self.value, float) and not math.isfinite(self.value):
            raise InvalidSignal("evidence value must be finite")
        if not (self.value is None or isinstance(self.value, float | int | str | bool)):
            raise InvalidSignal("evidence value must be a plain float, int, str, bool or None")


@dataclass(frozen=True)
class NoSignal:
    strategy_id: str
    strategy_version: str
    exchange: str
    symbol: str
    timeframe: Timeframe
    decision_candle_open_ms: int
    decision_time_ms: int
    reasons: tuple[NoSignalReason, ...]
    evidence: tuple[Evidence, ...] = ()

    def __post_init__(self) -> None:
        for name in ("strategy_id", "strategy_version", "exchange", "symbol"):
            _text(getattr(self, name), name)
        if not isinstance(self.timeframe, Timeframe):
            raise InvalidSignal("timeframe must be a Timeframe")
        _ms(self.decision_candle_open_ms, "decision_candle_open_ms")
        _ms(self.decision_time_ms, "decision_time_ms")
        if not isinstance(self.reasons, tuple) or not self.reasons or len(set(self.reasons)) != len(self.reasons) \
                or not all(isinstance(r, NoSignalReason) for r in self.reasons):
            raise InvalidSignal("reasons must be a non-empty tuple of distinct NoSignalReason values")
        if not isinstance(self.evidence, tuple) or not all(isinstance(e, Evidence) for e in self.evidence):
            raise InvalidSignal("evidence must be a tuple of Evidence")
        if any(e.available_at_ms > self.decision_time_ms for e in self.evidence):
            raise InvalidSignal("evidence is newer than the decision time")


def signal_identity(strategy_id: str, strategy_version: str, config_hash: str, exchange: str, symbol: str,
                    timeframe: Timeframe, decision_candle_open_ms: int, direction: Direction,
                    logical_key: str | None = None) -> str:
    """The logical decision: the same inputs always give the same id; evidence and levels are not part of it.

    Without a `logical_key` the decision is identified by its candle (id v1). A strategy whose setup lives across
    several candles (a breakout seen again one candle later) passes a stable `logical_key` for that setup instead; the
    decision candle then leaves the id (id v2), so re-evaluating the same setup gives the same id and a different
    content fingerprint, i.e. a revision, never an unrelated duplicate signal."""
    base = {"strategy_id": strategy_id, "strategy_version": strategy_version, "config_hash": config_hash,
            "exchange": exchange, "symbol": symbol, "timeframe": timeframe, "direction": direction}
    if logical_key is None:
        return sha256_hex({"kind": "signal-id-v1", **base, "decision_candle_open_ms": decision_candle_open_ms})
    return sha256_hex({"kind": "signal-id-v2", **base, "logical_key": logical_key})


@dataclass(frozen=True)
class Signal:
    signal_id: str
    strategy_id: str
    strategy_version: str
    config_hash: str
    exchange: str
    symbol: str
    timeframe: Timeframe
    direction: Direction
    decision_candle_open_ms: int
    decision_time_ms: int
    created_at_ms: int
    entry_zone_low: Decimal
    entry_zone_high: Decimal
    stop_loss: Decimal
    take_profit_levels: tuple[Decimal, ...]
    risk_reward: Decimal
    confidence_score: float  # an uncalibrated research score in [0, 1], NOT a probability of profit
    market_regime: Regime
    indicator_evidence: tuple[Evidence, ...]
    structure_evidence: tuple[Evidence, ...]
    contradicting_evidence: tuple[Evidence, ...]
    invalidation_conditions: tuple[str, ...]
    expires_at_ms: int
    source_fingerprints: tuple[tuple[str, str], ...]  # (timeframe text, series fingerprint), sorted
    data_timestamps: tuple[tuple[str, int], ...]  # (name, milliseconds), sorted
    content_fingerprint: str
    logical_key: str | None = None  # a stable setup id (e.g. a breakout) that replaces the candle in signal_id

    def __post_init__(self) -> None:
        for name in ("strategy_id", "strategy_version", "exchange", "symbol"):
            _text(getattr(self, name), name)
        if self.logical_key is not None:
            _text(self.logical_key, "logical_key")
        if not isinstance(self.timeframe, Timeframe):
            raise InvalidSignal("timeframe must be a Timeframe")
        if self.direction is not Direction.LONG:
            raise InvalidSignal("only LONG signals exist in v1")
        if not isinstance(self.market_regime, Regime):
            raise InvalidSignal("market_regime must be a Regime")
        for name in ("signal_id", "config_hash", "content_fingerprint"):
            if not isinstance(getattr(self, name), str) or not HEX64.match(getattr(self, name)):
                raise InvalidSignal(f"{name} must be 64 lowercase hex characters")
        for name in ("decision_candle_open_ms", "decision_time_ms", "created_at_ms", "expires_at_ms"):
            _ms(getattr(self, name), name)
        if self.decision_time_ms < self.decision_candle_open_ms + self.timeframe.duration_ms:
            raise InvalidSignal("the decision cannot precede the close of its candle")
        if self.created_at_ms != self.decision_time_ms:
            raise InvalidSignal("created_at_ms must equal decision_time_ms (no wall clock)")
        if self.expires_at_ms <= self.decision_time_ms:
            raise InvalidSignal("the signal must expire after its decision time")
        low = _price(self.entry_zone_low, "entry_zone_low")
        high = _price(self.entry_zone_high, "entry_zone_high")
        stop = _price(self.stop_loss, "stop_loss")
        if not isinstance(self.take_profit_levels, tuple) or not self.take_profit_levels:
            raise InvalidSignal("take_profit_levels must be a non-empty tuple")
        targets = [_price(t, "take_profit level") for t in self.take_profit_levels]
        if not (stop < low <= high < targets[0]) or any(a >= b for a, b in zip(targets, targets[1:], strict=False)):
            raise InvalidSignal("a long needs stop < entry zone <= first target, with strictly rising targets")
        _check_risk_reward(stop, low, high, targets[0], _price(self.risk_reward, "risk_reward"))
        if isinstance(self.confidence_score, bool) or not isinstance(self.confidence_score, float | int) \
                or not math.isfinite(self.confidence_score) or not 0.0 <= self.confidence_score <= 1.0:
            raise InvalidSignal("confidence_score must be a finite number in [0, 1]")
        for name in ("indicator_evidence", "structure_evidence", "contradicting_evidence"):
            items = getattr(self, name)
            if not isinstance(items, tuple) or not all(isinstance(e, Evidence) for e in items):
                raise InvalidSignal(f"{name} must be a tuple of Evidence")
            if any(e.available_at_ms > self.decision_time_ms for e in items):
                raise InvalidSignal(f"{name} contains information newer than the decision time")
        if not (self.indicator_evidence or self.structure_evidence):
            raise InvalidSignal("a signal needs supporting evidence")
        if not isinstance(self.invalidation_conditions, tuple) or not self.invalidation_conditions \
                or not all(isinstance(c, str) and c.strip() for c in self.invalidation_conditions):
            raise InvalidSignal("invalidation_conditions must be a non-empty tuple of non-empty strings")
        _sorted_pairs(self.source_fingerprints, str, "source_fingerprints")
        _sorted_pairs(self.data_timestamps, int, "data_timestamps")
        if not self.source_fingerprints:
            raise InvalidSignal("source_fingerprints cannot be empty")
        expected_id = signal_identity(self.strategy_id, self.strategy_version, self.config_hash, self.exchange,
                                      self.symbol, self.timeframe, self.decision_candle_open_ms, self.direction,
                                      self.logical_key)
        if self.signal_id != expected_id:
            raise InvalidSignal("signal_id does not match the logical decision")
        if self.content_fingerprint != _content_fingerprint(self):
            raise InvalidSignal("content_fingerprint does not match the signal content")

    @classmethod
    def create(cls, *, strategy_id: str, strategy_version: str, config_hash: str, exchange: str, symbol: str,
               timeframe: Timeframe, decision_candle_open_ms: int, decision_time_ms: int,
               entry_zone_low: Decimal, entry_zone_high: Decimal, stop_loss: Decimal,
               take_profit_levels: tuple[Decimal, ...], risk_reward: Decimal, confidence_score: float,
               market_regime: Regime, indicator_evidence: tuple[Evidence, ...],
               structure_evidence: tuple[Evidence, ...], contradicting_evidence: tuple[Evidence, ...],
               invalidation_conditions: tuple[str, ...], expires_at_ms: int,
               source_fingerprints: tuple[tuple[str, str], ...],
               data_timestamps: tuple[tuple[str, int], ...], logical_key: str | None = None) -> Signal:
        """The only supported way to build a Signal: computes signal_id and content_fingerprint."""
        fields: dict[str, Any] = dict(
            signal_id=signal_identity(strategy_id, strategy_version, config_hash, exchange, symbol, timeframe,
                                      decision_candle_open_ms, Direction.LONG, logical_key),
            strategy_id=strategy_id, strategy_version=strategy_version, config_hash=config_hash, exchange=exchange,
            symbol=symbol, timeframe=timeframe, direction=Direction.LONG,
            decision_candle_open_ms=decision_candle_open_ms, decision_time_ms=decision_time_ms,
            created_at_ms=decision_time_ms, entry_zone_low=entry_zone_low, entry_zone_high=entry_zone_high,
            stop_loss=stop_loss, take_profit_levels=take_profit_levels, risk_reward=risk_reward,
            confidence_score=confidence_score, market_regime=market_regime, indicator_evidence=indicator_evidence,
            structure_evidence=structure_evidence, contradicting_evidence=contradicting_evidence,
            invalidation_conditions=invalidation_conditions, expires_at_ms=expires_at_ms,
            source_fingerprints=source_fingerprints, data_timestamps=data_timestamps, logical_key=logical_key)
        try:
            fingerprint = _fingerprint_of(fields)
        except (ValueError, TypeError) as exc:  # a value that cannot be serialized cannot be a valid signal
            raise InvalidSignal(f"signal content cannot be serialized: {exc}") from exc
        return cls(**fields, content_fingerprint=fingerprint)

    def revised(self, **changes: Any) -> Signal:
        """A new Signal with changed content for the same logical decision (a revision, never an edit)."""
        derived = ("signal_id", "content_fingerprint", "direction", "created_at_ms")
        data = {k: getattr(self, k) for k in self.__dataclass_fields__ if k not in derived}
        data.update(changes)
        return Signal.create(**data)


def _sorted_pairs(pairs: object, value_type: type, name: str) -> None:
    if not isinstance(pairs, tuple) or not all(
            isinstance(p, tuple) and len(p) == 2 and isinstance(p[0], str) and p[0].strip()
            and isinstance(p[1], value_type) and not isinstance(p[1], bool) for p in pairs):
        raise InvalidSignal(f"{name} must be a tuple of (name, {value_type.__name__}) pairs")
    keys = [p[0] for p in pairs]
    if keys != sorted(set(keys)):
        raise InvalidSignal(f"{name} must be sorted by name with unique names")


def _fingerprint_of(fields: dict[str, Any]) -> str:
    body = {k: v for k, v in fields.items() if k != "content_fingerprint"}
    return sha256_hex({"kind": "signal-content-v1", **body})


def _content_fingerprint(signal: Signal) -> str:
    return _fingerprint_of({name: getattr(signal, name) for name in Signal.__dataclass_fields__})
