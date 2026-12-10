"""M4.5: the mean-reversion research baseline, on hand-built range-bound fixtures (BB 8, RSI 5, ATR 3)."""
import dataclasses
from decimal import Decimal, localcontext

import pytest

from tests.test_analytics_mtf import H1, HOUR0, make
from tradeplat.analytics.indicators.atr import atr
from tradeplat.analytics.indicators.bollinger import bollinger
from tradeplat.analytics.indicators.rsi import rsi
from tradeplat.analytics.structure import trend
from tradeplat.core.schemas import Regime
from tradeplat.core.timeframes import Timeframe
from tradeplat.strategies.config import StrategyConfig
from tradeplat.strategies.context import MarketContext, TimeframeInputs, build_context
from tradeplat.strategies.contract import NoSignal, Signal, Stance
from tradeplat.strategies.contract import NoSignalReason as R
from tradeplat.strategies.errors import InvalidConfig, InvalidSignal
from tradeplat.strategies.mean_reversion import MeanReversion, MeanReversionConfig, _levels, build_inputs
from tradeplat.strategies.registry import StrategyRegistry

D = Timeframe.D1
S = MeanReversion()
TRIANGLE = [100, 106, 94, 105, 95, 104, 96, 103, 97, 102, 98, 101.5, 98.5, 101, 99, 100.8, 99.4, 100.5, 99.8]
RANGE_CLOSES = [float(x) for x in TRIANGLE] + [93.0]  # a confirmed range, then a close below the lower band
UP_BASE = [100, 103, 99, 102, 98, 104, 100, 103, 99, 102, 97, 103, 100, 104, 98, 102, 99, 103, 100]


def cfg(**over) -> MeanReversionConfig:
    base = dict(strategy_id="mean_reversion", strategy_version="1", config_version=1, bb_period=8, rsi_period=5,
                atr_period=3, pivot_left=1, pivot_right=1)
    return MeanReversionConfig(**{**base, **over})


def context(closes, config=None, higher_closes=None, *, as_of=None):
    config = config or cfg()
    lower = make(H1, HOUR0, closes)
    higher = None if higher_closes is None else make(D, D.floor(HOUR0), higher_closes)
    return build_context(build_inputs(lower, config), None if higher is None else build_inputs(higher, config),
                         as_of_ms=lower.available_at_ms[-1] if as_of is None else as_of)


def decide(closes, config=None, higher_closes=None, **kw):
    config = config or cfg()
    return S.evaluate(context(closes, config, higher_closes, **kw), config)


def override(ctx: MarketContext, name: str, value: float | None) -> MarketContext:
    obs = tuple(dataclasses.replace(o, value=value) if o.name == name and o.timeframe == ctx.timeframe else o
                for o in ctx.indicators)
    return dataclasses.replace(ctx, indicators=obs)


def reasons(result):
    assert isinstance(result, NoSignal)
    return result.reasons


FILLER = [100.0, 101.0] * 134
LONG_RANGE = FILLER + RANGE_CLOSES  # 288 hourly candles: enough for the daily higher timeframe
RANGE_DAYS = [float(x) for x in TRIANGLE]
UP_DAYS: list[float] = []
DOWN_DAYS: list[float] = []
v = 100.0
for i in range(12):
    v += 6.0 if i % 3 else -3.0
    UP_DAYS.append(round(v, 2))
v = 300.0
for i in range(12):
    v += -6.0 if i % 3 else 3.0
    DOWN_DAYS.append(round(v, 2))


# ---------- a known valid signal ----------

def test_known_valid_mean_reversion_signal():
    c = context(RANGE_CLOSES)
    sig = S.evaluate(c, cfg())
    assert isinstance(sig, Signal)
    assert (sig.strategy_id, sig.strategy_version, sig.timeframe) == ("mean_reversion", "1", H1)
    assert sig.direction.value == "LONG"
    assert sig.market_regime is Regime.UNKNOWN  # only 20 candles: the volatility regime is still warming up
    longer = decide(LONG_RANGE)
    assert isinstance(longer, Signal) and longer.market_regime in (Regime.SIDEWAYS, Regime.LOW_VOLATILITY,
                                                                   Regime.VOLATILITY_EXPANSION)
    assert sig.confidence_score == pytest.approx(0.75)
    assert sig.expires_at_ms == sig.decision_time_ms + 4 * H1.duration_ms and sig.config_hash == cfg().config_hash
    assert {e.name for e in sig.indicator_evidence} == {"bollinger_deviation", "rsi", "atr"}
    assert [e.name for e in sig.structure_evidence] == ["confirmed_range"] and sig.contradicting_evidence == ()
    assert all(e.available_at_ms <= sig.decision_time_ms for e in sig.indicator_evidence + sig.structure_evidence)
    assert dict(sig.data_timestamps) == {"decision_candle_open_ms": c.decision_candle_open_ms,
                                         "decision_time_ms": c.decision_time_ms}
    assert sig.source_fingerprints == c.source_fingerprints and len(sig.invalidation_conditions) == 3


def test_exact_decimal_levels_and_risk_reward():
    c = context(RANGE_CLOSES)
    sig = S.evaluate(c, cfg())
    assert isinstance(sig, Signal)
    close, a = Decimal(repr(c.lower.close[-1])), Decimal(repr(atr(c.lower, 3).values[-1]))
    middle = Decimal(repr(bollinger(c.lower, 8, 2.0).middle.values[-1]))
    with localcontext() as ctx:
        ctx.prec = 50
        assert sig.take_profit_levels == (middle,) and sig.stop_loss == close - a * Decimal("1.5")
        assert sig.entry_zone_low == close - a * Decimal("0.25") / 2
        assert sig.entry_zone_high == close + a * Decimal("0.25") / 2
        assert sig.risk_reward == (middle - close) / (close - sig.stop_loss)
    assert sig.stop_loss < sig.entry_zone_low <= sig.entry_zone_high < sig.take_profit_levels[0]
    assert all(isinstance(x, Decimal) for x in (sig.entry_zone_low, sig.stop_loss, sig.risk_reward))
    assert sig.risk_reward >= 1
    p = S.calculate_position_parameters(c, cfg())
    assert (p.entry_zone_low, p.stop_loss, p.take_profit_levels, p.risk_reward) == (
        sig.entry_zone_low, sig.stop_loss, sig.take_profit_levels, sig.risk_reward)


# ---------- gates ----------

def test_close_must_be_strictly_below_the_lower_band():
    c = context(RANGE_CLOSES)
    close = c.lower.close[-1]
    assert isinstance(S.evaluate(override(c, "bb_lower_8", close + 1e-9), cfg()), Signal)
    for lower in (close, close - 1e-9, close - 5.0):
        r = S.evaluate(override(c, "bb_lower_8", lower), cfg())
        assert reasons(r) == (R.CONFLICT,)
        dev = next(e for e in r.evidence if e.name == "bollinger_deviation")
        assert dev.stance is Stance.CONTRADICTS
    assert reasons(decide(RANGE_CLOSES[:-1] + [100.0])) == (R.CONFLICT,)  # a close inside the bands


def test_rsi_must_be_below_the_maximum():
    c = context(RANGE_CLOSES)
    assert isinstance(S.evaluate(override(c, "rsi_5", 34.999), cfg()), Signal)
    for value in (35.0, 35.001, 80.0):
        r = S.evaluate(override(c, "rsi_5", value), cfg())
        assert reasons(r) == (R.CONFLICT,)
        assert any(e.name == "rsi" and e.stance is Stance.CONTRADICTS for e in r.evidence)
    assert isinstance(decide(RANGE_CLOSES, cfg(rsi_max=40.0)), Signal)
    assert reasons(decide(RANGE_CLOSES, cfg(rsi_max=20.0))) == (R.CONFLICT,)


def test_trending_markets_are_rejected_up_and_down():
    up = decide([float(x) for x in UP_BASE] + [90.0])
    assert isinstance(up, NoSignal) and R.REGIME_FILTER in up.reasons
    assert any(e.name == "confirmed_range" and e.stance is Stance.CONTRADICTS and e.value == "up" for e in up.evidence)
    down, v = [], 300.0
    for i in range(40):
        v += -3.0 if i % 3 else 2.0
        down.append(round(v, 2))
    r = decide(down)
    assert isinstance(r, NoSignal) and R.REGIME_FILTER in r.reasons
    assert any(e.name == "confirmed_range" and e.value == "down" for e in r.evidence)


def test_zero_atr_gives_invalid_levels():
    c = context(RANGE_CLOSES)
    r = S.evaluate(override(c, "atr_3", 0.0), cfg())
    assert reasons(r) == (R.INVALID_LEVELS,) and any(e.name == "atr" and e.stance is Stance.CONTRADICTS
                                                      for e in r.evidence)
    assert _levels(100.0, 0.0, 101.0, cfg()) is None and _levels(100.0, -1.0, 101.0, cfg()) is None


def test_warmup_and_missing_indicators():
    for n in (2, 6):
        assert reasons(decide(RANGE_CLOSES[:n])) == (R.WARMUP,)
    lower = make(H1, HOUR0, RANGE_CLOSES)
    none = build_context(TimeframeInputs(lower), as_of_ms=lower.available_at_ms[-1])
    assert reasons(S.evaluate(none, cfg())) == (R.UNKNOWN_CONTEXT,)
    bands = bollinger(lower, 8, 2.0)
    partial = TimeframeInputs(lower, indicators=(bands.middle, rsi(lower, 5), atr(lower, 3)), trend=trend(lower, 1, 1))
    assert reasons(S.evaluate(build_context(partial, as_of_ms=lower.available_at_ms[-1]), cfg())) == (
        R.UNKNOWN_CONTEXT,)  # the lower band is missing


def test_stale_context():
    lower = make(H1, HOUR0, RANGE_CLOSES)
    t, h = lower.available_at_ms[-1], H1.duration_ms
    inputs = build_inputs(lower, cfg())
    assert isinstance(S.evaluate(build_context(inputs, as_of_ms=t + 2 * h), cfg()), Signal)
    assert reasons(S.evaluate(build_context(inputs, as_of_ms=t + 2 * h + 1), cfg())) == (R.STALE,)


def test_invalid_target_and_risk_reward_floor():
    c = context(RANGE_CLOSES)
    close = c.lower.close[-1]
    for middle in (close, close - 1.0, close + 0.01):  # target at, below, or inside the entry zone
        assert reasons(S.evaluate(override(c, "bb_middle_8", middle), cfg())) == (R.INVALID_LEVELS,)
    tiny = cfg(min_risk_reward=0.0001)  # the ratio floor alone must not be what rejects a target inside the zone
    assert reasons(S.evaluate(override(c, "bb_middle_8", close + 0.01), tiny)) == (R.INVALID_LEVELS,)
    with pytest.raises(InvalidSignal):
        S.calculate_position_parameters(override(c, "bb_middle_8", close - 1.0), cfg())
    assert reasons(decide(RANGE_CLOSES, cfg(min_risk_reward=2.0))) == (R.INVALID_LEVELS,)  # ratio is about 1.23
    assert isinstance(decide(RANGE_CLOSES, cfg(min_risk_reward=1.2)), Signal)
    assert isinstance(decide(RANGE_CLOSES, cfg(atr_stop_multiple=1.0, min_risk_reward=1.5)), Signal)  # closer stop


def test_score_threshold():
    assert isinstance(decide(RANGE_CLOSES, cfg(min_score=0.75)), Signal)
    r = decide(RANGE_CLOSES, cfg(min_score=0.76))
    assert reasons(r) == (R.BELOW_THRESHOLD,) and len(r.evidence) == 4


# ---------- higher timeframe ----------

def test_optional_higher_timeframe_up_down_range_and_missing():
    up = decide(LONG_RANGE, higher_closes=UP_DAYS)
    assert isinstance(up, Signal) and up.confidence_score == pytest.approx(0.85)
    down = decide(LONG_RANGE, higher_closes=DOWN_DAYS)  # contradicts but does not gate when optional
    assert isinstance(down, Signal) and down.confidence_score == pytest.approx(0.75)
    assert [e.name for e in down.contradicting_evidence] == ["htf_trend"]
    flat = decide(LONG_RANGE, higher_closes=RANGE_DAYS)
    assert isinstance(flat, Signal) and flat.confidence_score == pytest.approx(0.75)
    assert flat.contradicting_evidence == ()
    assert isinstance(decide(LONG_RANGE), Signal)  # no higher timeframe at all


def test_required_higher_timeframe():
    need = cfg(require_higher_timeframe=True)
    assert isinstance(decide(LONG_RANGE, need, UP_DAYS), Signal)
    assert isinstance(decide(LONG_RANGE, need, RANGE_DAYS), Signal)  # UP or RANGE may continue
    assert reasons(decide(LONG_RANGE, need)) == (R.MISSING_HTF,)
    r = decide(LONG_RANGE, need, DOWN_DAYS)
    assert reasons(r) == (R.CONFLICT,) and any(e.name == "htf_trend" and e.value == "down" for e in r.evidence)
    assert reasons(decide(LONG_RANGE, need, UP_DAYS[:2])) in ((R.MISSING_HTF,), (R.WARMUP,))


def test_future_higher_candles_cannot_change_the_decision():
    lower = make(H1, HOUR0, LONG_RANGE)
    known = sum(1 for k in range(len(UP_DAYS)) if D.floor(HOUR0) + (k + 1) * D.duration_ms + 2000
                <= lower.available_at_ms[-1])
    base = decide(LONG_RANGE, higher_closes=UP_DAYS[:known])
    poisoned = decide(LONG_RANGE, higher_closes=UP_DAYS[:known] + [1e9, 0.5, 1e9][: len(UP_DAYS) - known])
    assert isinstance(base, Signal) and isinstance(poisoned, Signal)
    assert base.indicator_evidence == poisoned.indicator_evidence
    assert base.take_profit_levels == poisoned.take_profit_levels


# ---------- determinism, identity, look-ahead ----------

def test_determinism_identity_and_revisions():
    a, b = decide(RANGE_CLOSES), decide(RANGE_CLOSES)
    assert isinstance(a, Signal) and a == b and a.signal_id == b.signal_id
    assert a.content_fingerprint == b.content_fingerprint
    other = decide(RANGE_CLOSES, cfg(min_risk_reward=1.1))
    assert isinstance(other, Signal) and other.signal_id != a.signal_id  # the config hash is part of the id
    fixed = RANGE_CLOSES[:]
    fixed[2] += 0.01  # a corrected earlier candle
    c = decide(fixed)
    assert isinstance(c, Signal) and c.signal_id == a.signal_id and c.content_fingerprint != a.content_fingerprint
    assert c.source_fingerprints != a.source_fingerprints


def test_prefix_invariance_and_as_of():
    closes = LONG_RANGE
    full = make(H1, HOUR0, closes)
    bands, r5, a3, tr = bollinger(full, 8, 2.0), rsi(full, 5), atr(full, 3), trend(full, 1, 1)
    for k in (60, 150, 250, 288):
        c = context(closes[:k])
        got = {o.name: o.value for o in c.indicators}
        assert got == {"bb_middle_8": bands.middle.values[k - 1], "bb_lower_8": bands.lower.values[k - 1],
                       "rsi_5": r5.values[k - 1], "atr_3": a3.values[k - 1]}
        assert c.trend(H1).value == tr.trends[k - 1] and S.evaluate(c, cfg()) == S.evaluate(context(closes[:k]), cfg())
    lower = make(H1, HOUR0, RANGE_CLOSES)
    later = S.evaluate(build_context(build_inputs(lower, cfg()), as_of_ms=lower.available_at_ms[-1] + 1), cfg())
    assert later == decide(RANGE_CLOSES)


# ---------- config, metadata, registry ----------

@pytest.mark.parametrize("over", [
    dict(strategy_id="other"), dict(bb_period=0), dict(bb_period=True), dict(bb_multiplier=0.0),
    dict(bb_multiplier=float("nan")), dict(rsi_max=0.0), dict(rsi_max=101.0), dict(rsi_max=float("inf")),
    dict(atr_stop_multiple=0.0), dict(entry_width_atr=0.0), dict(entry_width_atr=3.0), dict(min_risk_reward=0.0),
    dict(min_risk_reward=-1.0), dict(min_score=1.1), dict(min_score=-0.1), dict(min_score=False),
    dict(expiry_bars=0), dict(max_context_age_bars=0), dict(require_higher_timeframe=1), dict(pivot_right=0),
    dict(weights=()), dict(config_version=0), dict(atr_period=1.5), dict(rsi_period=-1),
])
def test_invalid_config(over):
    with pytest.raises(InvalidConfig):
        cfg(**over)


def test_defaults_hash_metadata_registry_and_explanation():
    d = MeanReversionConfig("mean_reversion", "1", 1)
    assert (d.bb_period, d.bb_multiplier, d.rsi_period, d.rsi_max, d.atr_period, d.atr_stop_multiple,
            d.entry_width_atr, d.min_score, d.expiry_bars, d.max_context_age_bars, d.require_higher_timeframe) == (
        20, 2.0, 14, 35.0, 14, 1.5, 0.25, 0.60, 4, 2, False)
    base = cfg().config_hash
    for over in (dict(bb_period=9), dict(rsi_max=30.0), dict(min_score=0.5), dict(expiry_bars=5),
                 dict(min_risk_reward=1.5), dict(require_higher_timeframe=True)):
        assert cfg(**over).config_hash != base
    with pytest.raises(dataclasses.FrozenInstanceError):
        d.bb_period = 5  # type: ignore[misc]
    with pytest.raises(InvalidConfig):
        S.validate_config(StrategyConfig("mean_reversion", "1", 1))
    with pytest.raises(InvalidConfig):
        S.validate_config(cfg(strategy_version="2"))
    m = S.get_metadata()
    assert m.long_only and m.research_baseline and not m.confidence_is_probability
    reg = StrategyRegistry()
    reg.register(S)
    assert reg.get("mean_reversion", "1") is S
    exp = S.explain(context(RANGE_CLOSES), cfg())
    assert exp is not None and exp.score == pytest.approx(0.75) and len(exp.supporting) == 4
    assert exp.confidence_label == "UNCALIBRATED_RESEARCH_SCORE" and len(exp.invalidation_conditions) == 3
    assert S.explain(context(RANGE_CLOSES[:3]), cfg()) is None
    rejected = S.explain(context(RANGE_CLOSES[:-1] + [100.0]), cfg())
    assert rejected is not None and len(rejected.contradicting) >= 1 and rejected.score is not None
