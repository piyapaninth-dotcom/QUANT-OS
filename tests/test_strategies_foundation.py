"""M4.1: strategy contract, configuration, identity, registry and purity."""
import dataclasses
import math
import re
from decimal import Decimal
from pathlib import Path

import pytest

from tradeplat.core.schemas import Regime
from tradeplat.core.timeframes import Timeframe
from tradeplat.strategies.base import BaseStrategy, PositionParameters, StrategyMetadata
from tradeplat.strategies.canonical import canonical_json, sha256_hex
from tradeplat.strategies.config import StrategyConfig, check_finite, check_period, check_weight
from tradeplat.strategies.contract import (
    Direction,
    Evidence,
    EvidenceCategory,
    NoSignal,
    NoSignalReason,
    Signal,
    Stance,
    signal_identity,
)
from tradeplat.strategies.errors import InvalidConfig, InvalidSignal, RegistryError
from tradeplat.strategies.registry import StrategyRegistry

H1 = Timeframe.H1
HOUR = H1.duration_ms
OPEN = 1_700_000_000_000 // HOUR * HOUR
DECISION = OPEN + HOUR + 2000  # candle close plus a 2 s settle margin
HASH = "a" * 64


def ev(name="ema_alignment", stance=Stance.SUPPORTS, avail=DECISION, value: object = 1.5, open_ms=OPEN):
    return Evidence(EvidenceCategory.TREND, name, value, H1, open_ms, avail, stance, "because")  # type: ignore[arg-type]


def make(**over):
    base = dict(
        strategy_id="trend", strategy_version="1.0", config_hash=HASH, exchange="binance", symbol="BTCUSDT",
        timeframe=H1, decision_candle_open_ms=OPEN, decision_time_ms=DECISION,
        entry_zone_low=Decimal("100"), entry_zone_high=Decimal("101"), stop_loss=Decimal("95"),
        take_profit_levels=(Decimal("110"), Decimal("120")), risk_reward=Decimal("1.75"), confidence_score=0.6,
        market_regime=Regime.WEAK_UPTREND, indicator_evidence=(ev(),), structure_evidence=(),
        contradicting_evidence=(ev("rsi_high", Stance.CONTRADICTS),), invalidation_conditions=("close below 95",),
        expires_at_ms=DECISION + 4 * HOUR, source_fingerprints=((H1.value, "f" * 64),),
        data_timestamps=(("decision_candle_open_ms", OPEN),))
    base.update(over)
    return Signal.create(**base)


# ---------- Signal ----------

def test_a_valid_signal_and_its_invariants():
    s = make()
    assert s.direction is Direction.LONG and s.created_at_ms == s.decision_time_ms == DECISION
    assert re.fullmatch(r"[0-9a-f]{64}", s.signal_id) and re.fullmatch(r"[0-9a-f]{64}", s.content_fingerprint)
    with pytest.raises(dataclasses.FrozenInstanceError):
        s.confidence_score = 1.0  # type: ignore[misc]
    assert isinstance(s.take_profit_levels, tuple) and isinstance(s.indicator_evidence, tuple)


def test_long_only_is_enforced():
    with pytest.raises(ValueError):
        Direction("SHORT")
    s = make()
    with pytest.raises(InvalidSignal):
        dataclasses.replace(s, direction="SHORT")  # type: ignore[arg-type]


@pytest.mark.parametrize("over", [
    dict(entry_zone_low=Decimal("94")),                        # stop above the entry
    dict(entry_zone_low=Decimal("102"), entry_zone_high=Decimal("101")),  # inverted zone
    dict(take_profit_levels=(Decimal("100.5"),)),               # target inside the entry zone
    dict(take_profit_levels=(Decimal("120"), Decimal("110"))),  # not rising
    dict(take_profit_levels=(Decimal("110"), Decimal("110"))),  # not strictly rising
    dict(take_profit_levels=()),
    dict(stop_loss=Decimal("0")), dict(stop_loss=Decimal("-1")), dict(stop_loss=Decimal("NaN")),
    dict(entry_zone_high=Decimal("Infinity")), dict(stop_loss=95.0), dict(risk_reward=Decimal("0")),
])
def test_invalid_price_levels_are_refused(over):
    with pytest.raises(InvalidSignal):
        make(**over)


@pytest.mark.parametrize("bad", [-0.01, 1.01, math.nan, math.inf, True, "0.5", None])
def test_confidence_must_be_finite_and_in_unit_range(bad):
    with pytest.raises(InvalidSignal):
        make(confidence_score=bad)
    assert make(confidence_score=0.0).confidence_score == 0.0 and make(confidence_score=1.0).confidence_score == 1.0


def test_timing_rules():
    with pytest.raises(InvalidSignal):
        make(decision_time_ms=OPEN + HOUR - 1)  # before the candle closed
    with pytest.raises(InvalidSignal):
        make(expires_at_ms=DECISION)  # must expire strictly later
    with pytest.raises(InvalidSignal):
        make(decision_candle_open_ms=-1)
    with pytest.raises(InvalidSignal):
        make(decision_time_ms=True)
    s = make()
    with pytest.raises(InvalidSignal):
        dataclasses.replace(s, created_at_ms=s.decision_time_ms + 1)


def test_evidence_newer_than_the_decision_is_refused():
    late = ev("late", avail=DECISION + 1)
    for field in ("indicator_evidence", "structure_evidence", "contradicting_evidence"):
        with pytest.raises(InvalidSignal):
            make(**{field: (ev(), late)})
    assert make(indicator_evidence=(ev(avail=DECISION),)).decision_time_ms == DECISION  # equality is allowed


def test_evidence_validation():
    with pytest.raises(InvalidSignal):
        ev(avail=OPEN + HOUR - 1)  # cannot be known before its candle closed
    for bad in (math.nan, math.inf, object(), [1], b"x"):
        with pytest.raises(InvalidSignal):
            ev(value=bad)
    for ok in (1.5, 3, "up", True, None):
        assert ev(value=ok).value == ok
    with pytest.raises(InvalidSignal):
        Evidence("trend", "x", 1.0, H1, OPEN, DECISION, Stance.SUPPORTS, "e")  # type: ignore[arg-type]
    with pytest.raises(InvalidSignal):
        Evidence(EvidenceCategory.TREND, " ", 1.0, H1, OPEN, DECISION, Stance.SUPPORTS, "e")


def test_other_required_content():
    with pytest.raises(InvalidSignal):
        make(indicator_evidence=(), structure_evidence=())
    with pytest.raises(InvalidSignal):
        make(invalidation_conditions=())
    with pytest.raises(InvalidSignal):
        make(invalidation_conditions=("",))
    with pytest.raises(InvalidSignal):
        make(source_fingerprints=())
    with pytest.raises(InvalidSignal):
        make(data_timestamps=(("b", 1), ("a", 2)))  # unsorted
    with pytest.raises(InvalidSignal):
        make(data_timestamps=(("a", 1), ("a", 2)))  # duplicate
    with pytest.raises(InvalidSignal):
        make(config_hash="XYZ")
    with pytest.raises(InvalidSignal):
        make(market_regime="WEAK_UPTREND")


# ---------- identity and fingerprint ----------

def test_signal_id_is_the_logical_decision_and_stable():
    a, b = make(), make()
    assert a == b and a.signal_id == b.signal_id and a.content_fingerprint == b.content_fingerprint
    # evidence, levels and confidence do not change the logical id ...
    c = make(stop_loss=Decimal("94"), risk_reward=Decimal("1.5"), confidence_score=0.9,
             indicator_evidence=(ev(value=9.9),))
    assert c.signal_id == a.signal_id and c.content_fingerprint != a.content_fingerprint
    # ... but every identity field does
    for over in (dict(strategy_id="other"), dict(strategy_version="2.0"), dict(config_hash="b" * 64),
                 dict(exchange="bybit"), dict(symbol="ETHUSDT"), dict(timeframe=Timeframe.H4,
                                                                      decision_time_ms=OPEN + 4 * HOUR),
                 dict(decision_candle_open_ms=OPEN + HOUR, decision_time_ms=DECISION + HOUR,
                      expires_at_ms=DECISION + 5 * HOUR)):
        assert make(**over).signal_id != a.signal_id, over


def test_identity_golden_value_is_stable():
    sid = signal_identity("trend", "1.0", HASH, "binance", "BTCUSDT", H1, 1_699_999_200_000, Direction.LONG)
    assert sid == signal_identity("trend", "1.0", HASH, "binance", "BTCUSDT", H1, 1_699_999_200_000, Direction.LONG)
    assert sid == sha256_hex({"kind": "signal-id-v1", "strategy_id": "trend", "strategy_version": "1.0",
                              "config_hash": HASH, "exchange": "binance", "symbol": "BTCUSDT", "timeframe": "1h",
                              "decision_candle_open_ms": 1_699_999_200_000, "direction": "LONG"})
    assert re.fullmatch(r"[0-9a-f]{64}", sid)


@pytest.mark.parametrize("over", [
    dict(entry_zone_high=Decimal("101.5")), dict(take_profit_levels=(Decimal("110"), Decimal("121"))),
    dict(risk_reward=Decimal("1.8")), dict(confidence_score=0.61), dict(market_regime=Regime.STRONG_UPTREND),
    dict(invalidation_conditions=("close below 94",)), dict(expires_at_ms=DECISION + 5 * HOUR),
    dict(source_fingerprints=((H1.value, "e" * 64),)), dict(data_timestamps=(("decision_candle_open_ms", OPEN + 1),)),
    dict(structure_evidence=(ev("bos"),)), dict(contradicting_evidence=()),
])
def test_content_fingerprint_changes_with_any_content(over):
    assert make(**over).content_fingerprint != make().content_fingerprint


def test_decimal_text_form_does_not_change_identity():
    assert make(stop_loss=Decimal("95.00")).content_fingerprint == make(stop_loss=Decimal("95")).content_fingerprint


def test_forged_ids_are_refused_and_revisions_keep_the_logical_id():
    s = make()
    with pytest.raises(InvalidSignal):
        dataclasses.replace(s, signal_id="b" * 64)
    with pytest.raises(InvalidSignal):
        # content changed without recomputing the fingerprint
        dataclasses.replace(s, stop_loss=Decimal("94"), risk_reward=Decimal("1.5"))
    r = s.revised(stop_loss=Decimal("94"), risk_reward=Decimal("1.5"))
    assert r.signal_id == s.signal_id and r.content_fingerprint != s.content_fingerprint and r != s
    assert s.stop_loss == Decimal("95")  # the original is untouched


def test_serialization_is_canonical_and_rejects_unknown_types():
    assert canonical_json({"b": Decimal("1.50"), "a": (1, 2.5, "x", None, True)}) == \
        '{"a":[1,{"f":"2.5"},"x",null,true],"b":{"d":"1.5"}}'
    assert canonical_json({"x": 1}) == canonical_json({"x": 1})
    with pytest.raises(ValueError):
        canonical_json(math.nan)
    with pytest.raises(TypeError):
        canonical_json(object())
    assert sha256_hex(make()) == sha256_hex(make())


# ---------- NoSignal ----------

def test_no_signal_contract():
    n = NoSignal("trend", "1.0", "binance", "BTCUSDT", H1, OPEN, DECISION,
                 (NoSignalReason.WARMUP, NoSignalReason.CONFLICT), (ev(),))
    assert not isinstance(n, Signal) and len(n.reasons) == 2
    with pytest.raises(dataclasses.FrozenInstanceError):
        n.reasons = ()  # type: ignore[misc]
    for reasons in ((), (NoSignalReason.WARMUP, NoSignalReason.WARMUP), ("warmup",), [NoSignalReason.WARMUP]):
        with pytest.raises(InvalidSignal):
            NoSignal("trend", "1.0", "binance", "BTCUSDT", H1, OPEN, DECISION, reasons)  # type: ignore[arg-type]
    with pytest.raises(InvalidSignal):
        NoSignal("trend", "1.0", "binance", "BTCUSDT", H1, OPEN, DECISION, (NoSignalReason.STALE,),
                 (ev(avail=DECISION + 1),))
    assert {r.name for r in NoSignalReason} >= {"WARMUP", "MISSING_HTF", "STALE", "REGIME_FILTER", "CONFLICT",
                                                "BELOW_THRESHOLD", "INVALID_LEVELS", "INSUFFICIENT_HISTORY",
                                                "UNKNOWN_CONTEXT"}


# ---------- configuration ----------

@dataclasses.dataclass(frozen=True)
class DemoConfig(StrategyConfig):
    fast: int = 5
    slow: int = 20
    threshold: float = 0.5
    weight: float = 0.3

    def validate(self) -> None:
        super().validate()
        check_period(self.fast, "fast")
        check_period(self.slow, "slow")
        if self.fast >= self.slow:
            raise InvalidConfig("fast must be below slow")
        check_finite(self.threshold, "threshold", positive=True)
        check_weight(self.weight, "weight")


def cfg(**over):
    base = dict(strategy_id="demo", strategy_version="1.0", config_version=1)
    base.update(over)
    return DemoConfig(**base)


def test_config_validation():
    assert cfg().config_hash == cfg().config_hash
    for over in (dict(strategy_id=""), dict(strategy_id=5), dict(strategy_version=" "), dict(config_version=0),
                 dict(config_version=True), dict(config_version=1.5), dict(fast=0), dict(fast=True),
                 dict(fast=2.0), dict(slow=5), dict(threshold=math.nan), dict(threshold=math.inf),
                 dict(threshold=-1.0), dict(threshold=True), dict(weight=1.5), dict(weight=-0.1),
                 dict(weight=math.nan), dict(weight=False)):
        with pytest.raises(InvalidConfig):
            cfg(**over)
    assert cfg(weight=0).weight == 0 and cfg(weight=1).weight == 1  # inclusive bounds


def test_config_hash_is_stable_and_sensitive():
    h = cfg().config_hash
    assert re.fullmatch(r"[0-9a-f]{64}", h)
    assert cfg(slow=21).config_hash != h and cfg(config_version=2).config_hash != h
    assert cfg(strategy_version="1.1").config_hash != h and cfg(threshold=0.51).config_hash != h
    with pytest.raises(dataclasses.FrozenInstanceError):
        cfg().fast = 3  # type: ignore[misc]


# ---------- strategy interface and registry ----------

class Demo:
    strategy_id = "demo"
    strategy_version = "1.0"
    calls = 0

    def validate_config(self, config):
        Demo.calls += 1

    def evaluate(self, context, config):
        Demo.calls += 1
        return NoSignal(self.strategy_id, self.strategy_version, context.exchange, context.symbol, context.timeframe,
                        OPEN, DECISION, (NoSignalReason.WARMUP,))

    def calculate_position_parameters(self, context, config):
        return PositionParameters(Decimal(1), Decimal(1), Decimal(1), (Decimal(2),), Decimal(1))

    def get_metadata(self):
        return StrategyMetadata("demo", "1.0", "demo strategy")


def test_registry_rules():
    reg = StrategyRegistry()
    Demo.calls = 0
    reg.register(Demo())
    assert Demo.calls == 0  # registering never runs a strategy
    assert reg.keys() == (("demo", "1.0"),) and len(reg) == 1
    assert isinstance(reg.get("demo", "1.0"), Demo)
    with pytest.raises(RegistryError):
        reg.register(Demo())  # duplicate id and version
    other = Demo()
    other.strategy_version = "2.0"
    reg.register(other)
    assert reg.keys() == (("demo", "1.0"), ("demo", "2.0"))
    for key in (("nope", "1.0"), ("demo", "9.9")):
        with pytest.raises(RegistryError):
            reg.get(*key)

    class Bad:
        strategy_id = ""
        strategy_version = "1"

    with pytest.raises(RegistryError):
        reg.register(Bad())  # type: ignore[arg-type]

    class NotAStrategy:
        strategy_id = "x"
        strategy_version = "1"

    with pytest.raises(RegistryError):
        reg.register(NotAStrategy())  # type: ignore[arg-type]
    assert not hasattr(reg, "execute") and not hasattr(Demo, "place_order")
    assert isinstance(Demo(), BaseStrategy)


def test_registries_are_independent_instances():
    a, b = StrategyRegistry(), StrategyRegistry()
    a.register(Demo())
    assert len(a) == 1 and len(b) == 0


def test_metadata_labels_research_status():
    m = Demo().get_metadata()
    assert m.long_only and m.research_baseline and not m.confidence_is_probability


# ---------- purity ----------

def test_strategies_package_is_pure():
    forbidden = re.compile(
        r"^\s*(?:import|from)\s+(sqlalchemy|httpx|socket|requests|urllib|time|datetime|asyncio|alembic|random|uuid|"
        r"os|subprocess)\b", re.M)
    clock = re.compile(r"datetime\.(?:now|utcnow)|utcnow\(|time\.time|trusted_now|monotonic|(?<!\w)hash\(")
    root = Path(__file__).resolve().parent.parent / "tradeplat" / "strategies"
    files = list(root.rglob("*.py"))
    assert len(files) >= 6
    for f in files:
        text = f.read_text(encoding="utf-8")
        assert not forbidden.search(text), f"{f} imports an I/O, clock or random module"
        assert not clock.search(text), f"{f} reads a clock or uses hash()"
        for m in re.finditer(r"^\s*(?:from|import)\s+tradeplat\.(\S+)", text, re.M):
            banned = ("db", "api", "trading", "market_data")
            assert not m.group(1).startswith(banned), f"{f}: {m.group(0)}"
        for word in ("place_order", "submit_order", "PortfolioSnapshot", "TradeProposal", "RiskDecision"):
            assert word not in text, f"{f} mentions {word}"


# ---------- logical_key: one setup seen on several candles (M4.6 contract extension) ----------

def test_logical_key_identifies_the_setup_not_the_candle():
    a = make(logical_key="breakout:up:1")
    later = make(logical_key="breakout:up:1", decision_candle_open_ms=OPEN + HOUR, decision_time_ms=DECISION + HOUR,
                 expires_at_ms=DECISION + 4 * HOUR)
    assert a.signal_id == later.signal_id and a.content_fingerprint != later.content_fingerprint  # a revision
    assert a.signal_id != make().signal_id  # the key changes the id version
    assert a.signal_id != make(logical_key="breakout:up:2").signal_id
    plain = make(decision_candle_open_ms=OPEN + HOUR, decision_time_ms=DECISION + HOUR,
                 expires_at_ms=DECISION + 4 * HOUR)
    assert plain.signal_id != make().signal_id  # without a key the candle is part of the id (v1, unchanged)
    assert make().logical_key is None
    revised = a.revised(confidence_score=0.5)
    assert revised.signal_id == a.signal_id and revised.logical_key == a.logical_key
    for bad in ("", "  ", 5):
        with pytest.raises(InvalidSignal):
            make(logical_key=bad)
    with pytest.raises(InvalidSignal):
        dataclasses.replace(a, logical_key="breakout:up:2")  # a forged key does not match the id
    keyed = signal_identity("trend", "1.0", HASH, "binance", "BTCUSDT", H1, OPEN, Direction.LONG, "k")
    assert keyed == signal_identity("trend", "1.0", HASH, "binance", "BTCUSDT", H1, OPEN + 1, Direction.LONG, "k")


# ---------- risk/reward must be reachable from the entry zone: (T-H)/(H-S) <= R <= (T-L)/(L-S) ----------
# make(): zone 100..101, stop 95, first target 110, so the bounds are 9/6 = 1.5 and 10/5 = 2.

@pytest.mark.parametrize("rr", ["99", "0.0001", "1.4999999999999999", "2.0000000000000001"])
def test_a_false_risk_reward_is_refused(rr):
    with pytest.raises(InvalidSignal):
        make(risk_reward=Decimal(rr))


@pytest.mark.parametrize("rr", ["1.5", "1.75", "2", "2.00"])
def test_risk_reward_bounds_are_inclusive_and_exact(rr):
    assert make(risk_reward=Decimal(rr)).risk_reward == Decimal(rr)


def test_an_unusable_risk_reward_is_refused_not_rounded():
    for rr in ("NaN", "Infinity", "1E+999999"):
        with pytest.raises(InvalidSignal):
            make(risk_reward=Decimal(rr))
