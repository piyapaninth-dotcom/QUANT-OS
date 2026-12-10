"""M4.4: the trend-following research baseline, on small hand-built series (periods 3/6/5/3 keep fixtures short)."""
import dataclasses
from decimal import Decimal

import pytest

from tests.test_analytics_mtf import FAR, H1, HOUR0, M5, make
from tradeplat.analytics.indicators.atr import atr
from tradeplat.analytics.indicators.moving_average import ema
from tradeplat.analytics.indicators.rsi import rsi
from tradeplat.analytics.mtf import AlignReason
from tradeplat.analytics.structure import trend
from tradeplat.core.schemas import Regime
from tradeplat.core.timeframes import Timeframe
from tradeplat.strategies.context import MarketContext, TimeframeInputs, build_context
from tradeplat.strategies.contract import NoSignal, Signal, Stance
from tradeplat.strategies.contract import NoSignalReason as R
from tradeplat.strategies.errors import InvalidConfig, InvalidSignal
from tradeplat.strategies.registry import StrategyRegistry
from tradeplat.strategies.trend import TrendFollowing, TrendFollowingConfig, _levels, build_inputs

D = Timeframe.D1
S = TrendFollowing()


def cfg(**over) -> TrendFollowingConfig:
    base = dict(strategy_id="trend_following", strategy_version="1", config_version=1, ema_fast=3, ema_slow=6,
                rsi_period=5, rsi_lower=50.0, rsi_upper=80.0, atr_period=3, pivot_left=1, pivot_right=1)
    return TrendFollowingConfig(**{**base, **over})


def zigzag(n: int = 40, up: float = 3.0, down: float = -2.0, start: float = 100.0) -> list[float]:
    out, v = [], start
    for i in range(n):
        v += up if i % 3 else down
        out.append(round(v, 2))
    return out


def context(closes, config=None, higher_closes=None, *, as_of=None, tf=H1, start=HOUR0, htf=D, hstart=None):
    config = config or cfg()
    lower = make(tf, start, closes)
    higher = None if higher_closes is None else make(htf, D.floor(start) if hstart is None else hstart, higher_closes)
    return build_context(build_inputs(lower, config), None if higher is None else build_inputs(higher, config),
                         as_of_ms=lower.available_at_ms[-1] if as_of is None else as_of)


def decide(closes, config=None, higher_closes=None, **kw):
    config = config or cfg()
    return S.evaluate(context(closes, config, higher_closes, **kw), config)


UP_DAYS = zigzag(12, up=6.0, down=-3.0)  # an up-trending higher timeframe with confirmed pivots
DOWN_DAYS = zigzag(12, up=-6.0, down=3.0, start=300.0)
LOWER_FOR_DAYS = zigzag(24 * 12)  # long enough that the daily candles exist
WIDE = dict(rsi_upper=95.0)  # this long fixture ends at a high RSI; the gate itself is tested elsewhere


# ---------- a known valid long signal ----------

def test_known_valid_long_signal():
    c = context(zigzag())
    sig = S.evaluate(c, cfg())
    assert isinstance(sig, Signal)
    assert (sig.strategy_id, sig.strategy_version, sig.exchange, sig.symbol, sig.timeframe) == (
        "trend_following", "1", "binance", "BTCUSDT", H1)
    assert sig.direction.value == "LONG" and sig.market_regime is Regime.WEAK_UPTREND
    assert sig.confidence_score == pytest.approx(0.75)  # trend .25 + momentum .20 + structure .20 + volatility .10
    assert sig.decision_candle_open_ms == c.decision_candle_open_ms and sig.decision_time_ms == c.decision_time_ms
    assert sig.expires_at_ms == sig.decision_time_ms + 6 * H1.duration_ms and sig.config_hash == cfg().config_hash
    assert sig.source_fingerprints == c.source_fingerprints
    assert dict(sig.data_timestamps) == {"decision_candle_open_ms": c.decision_candle_open_ms,
                                         "decision_time_ms": c.decision_time_ms}
    assert {e.name for e in sig.indicator_evidence} == {"ema_alignment", "rsi", "atr"}
    assert [e.name for e in sig.structure_evidence] == ["confirmed_trend"] and sig.contradicting_evidence == ()
    assert all(e.available_at_ms <= sig.decision_time_ms for e in sig.indicator_evidence + sig.structure_evidence)
    assert len(sig.invalidation_conditions) == 4 and str(sig.stop_loss) in sig.invalidation_conditions[0]


def test_decimal_levels_are_consistent_with_the_reference_entry():
    c = context(zigzag())
    sig = S.evaluate(c, cfg())
    assert isinstance(sig, Signal)
    close = Decimal(repr(c.lower.close[-1]))
    a = Decimal(repr(atr(c.lower, 3).values[-1]))
    assert all(isinstance(x, Decimal) for x in (sig.entry_zone_low, sig.entry_zone_high, sig.stop_loss,
                                                *sig.take_profit_levels, sig.risk_reward))
    assert sig.stop_loss < sig.entry_zone_low <= sig.entry_zone_high < sig.take_profit_levels[0]
    half = a * Decimal("0.25") / 2
    assert sig.entry_zone_low == close - half and sig.entry_zone_high == close + half
    assert sig.stop_loss == close - a * 2
    assert sig.take_profit_levels[0] - close == sig.risk_reward * (close - sig.stop_loss)  # exact, no rounding
    assert sig.risk_reward == Decimal("2.0")
    p = S.calculate_position_parameters(c, cfg())
    assert (p.entry_zone_low, p.entry_zone_high, p.stop_loss, p.take_profit_levels, p.risk_reward) == (
        sig.entry_zone_low, sig.entry_zone_high, sig.stop_loss, sig.take_profit_levels, sig.risk_reward)
    wide = S.evaluate(context(zigzag(), cfg(reward_risk=3.0, entry_width_atr=0.5, atr_stop_multiple=1.5)),
                      cfg(reward_risk=3.0, entry_width_atr=0.5, atr_stop_multiple=1.5))
    assert isinstance(wide, Signal) and wide.risk_reward == Decimal("3.0")
    assert wide.take_profit_levels[0] - close == 3 * (close - wide.stop_loss)


# ---------- gates ----------

def reasons(result):
    assert isinstance(result, NoSignal)
    return result.reasons


def test_rsi_outside_the_range_is_a_conflict_with_visible_evidence():
    below = decide(zigzag(), cfg(rsi_lower=70.0, rsi_upper=80.0))  # RSI is about 68
    above = decide(zigzag(), cfg(rsi_lower=30.0, rsi_upper=60.0))
    for r in (below, above):
        assert reasons(r) == (R.CONFLICT,)
        rsi_ev = next(e for e in r.evidence if e.name == "rsi")
        assert rsi_ev.stance is Stance.CONTRADICTS and isinstance(rsi_ev.value, float)
        supporting = {e.name for e in r.evidence if e.stance is Stance.SUPPORTS}
        assert supporting == {"ema_alignment", "confirmed_trend", "atr"}
    assert isinstance(decide(zigzag(), cfg(rsi_lower=68.0, rsi_upper=69.0)), Signal)  # inside a narrow band


def test_falling_market_fails_ema_and_structure_and_nothing_is_hidden():
    r = decide(zigzag(up=-3.0, down=2.0, start=300.0))
    assert reasons(r) == (R.REGIME_FILTER, R.CONFLICT)
    names = {e.name for e in r.evidence if e.stance is Stance.CONTRADICTS}
    assert {"ema_alignment", "confirmed_trend", "rsi"} <= names


def test_ema_failure_alone_after_a_late_drop():
    closes = zigzag(40) + [zigzag(40)[-1] - 4.0 * k for k in range(1, 6)]
    r = decide(closes)
    assert isinstance(r, NoSignal) and R.CONFLICT in r.reasons
    assert any(e.name == "ema_alignment" and e.stance is Stance.CONTRADICTS for e in r.evidence)


def test_flat_market_has_no_signal_and_zero_atr_gives_no_levels():
    assert isinstance(decide([100.0] * 40), NoSignal)
    assert _levels(100.0, 0.0, cfg()) is None and _levels(100.0, -1.0, cfg()) is None
    assert _levels(100.0, 1.0, cfg()) is not None


def test_insufficient_history_is_warmup():
    for n in (2, 5):
        assert reasons(decide(zigzag(n))) == (R.WARMUP,)
    assert isinstance(decide(zigzag(40)), Signal)


def test_missing_indicators_in_context_is_unknown_context():
    lower = make(H1, HOUR0, zigzag())
    c = build_context(TimeframeInputs(lower), as_of_ms=lower.available_at_ms[-1])
    assert reasons(S.evaluate(c, cfg())) == (R.UNKNOWN_CONTEXT,)
    partial = TimeframeInputs(lower, indicators=(ema(lower, 3), ema(lower, 6), rsi(lower, 5)), trend=trend(lower, 1, 1))
    assert reasons(S.evaluate(build_context(partial, as_of_ms=lower.available_at_ms[-1]), cfg())) == (
        R.UNKNOWN_CONTEXT,)  # no ATR


def test_stale_context():
    lower = make(H1, HOUR0, zigzag())
    t = lower.available_at_ms[-1]
    ok = S.evaluate(build_context(build_inputs(lower, cfg()), as_of_ms=t + 2 * H1.duration_ms), cfg())
    assert isinstance(ok, Signal)  # exactly at the limit
    stale = S.evaluate(build_context(build_inputs(lower, cfg()), as_of_ms=t + 2 * H1.duration_ms + 1), cfg())
    assert reasons(stale) == (R.STALE,)
    fresh_cfg = cfg(max_context_age_bars=1)
    assert reasons(S.evaluate(build_context(build_inputs(lower, fresh_cfg), as_of_ms=t + 2 * H1.duration_ms),
                              fresh_cfg)) == (R.STALE,)


def test_confluence_below_threshold():
    assert isinstance(decide(zigzag(), cfg(min_score=0.75)), Signal)  # equality passes
    r = decide(zigzag(), cfg(min_score=0.76))
    assert reasons(r) == (R.BELOW_THRESHOLD,) and len(r.evidence) == 4  # the evidence is still reported


def test_invalid_levels_when_the_stop_would_not_be_positive():
    big = cfg(atr_stop_multiple=1000.0)
    r = decide(zigzag(), big)
    assert reasons(r) == (R.INVALID_LEVELS,)
    with pytest.raises(InvalidSignal):
        S.calculate_position_parameters(context(zigzag(), big), big)


# ---------- higher timeframe ----------

def test_higher_timeframe_is_evidence_when_optional():
    up = decide(LOWER_FOR_DAYS, cfg(**WIDE), UP_DAYS)
    assert isinstance(up, Signal) and up.confidence_score == pytest.approx(0.85)
    assert any(e.name == "htf_trend" and e.source_timeframe is D for e in up.indicator_evidence)
    assert "htf_candle_open_ms" in dict(up.data_timestamps)
    assert dict(up.source_fingerprints).keys() == {"1h", "1d"}
    down = decide(LOWER_FOR_DAYS, cfg(**WIDE), DOWN_DAYS)  # contradicts but is not a gate when optional
    assert isinstance(down, Signal) and down.confidence_score == pytest.approx(0.75)
    assert [e.name for e in down.contradicting_evidence] == ["htf_trend"]
    assert isinstance(decide(LOWER_FOR_DAYS, cfg(**WIDE), UP_DAYS[:1]), Signal)  # too short: no HTF evidence at all


def test_required_higher_timeframe():
    need = cfg(require_higher_timeframe=True, **WIDE)
    assert isinstance(decide(LOWER_FOR_DAYS, need, UP_DAYS), Signal)
    assert reasons(decide(LOWER_FOR_DAYS, need)) == (R.MISSING_HTF,)  # none supplied
    late = make(D, D.floor(HOUR0) + 40 * D.duration_ms, UP_DAYS)  # starts after what the lower candle needs
    c = build_context(build_inputs(make(H1, HOUR0, LOWER_FOR_DAYS), need), build_inputs(late, need),
                      as_of_ms=make(H1, HOUR0, LOWER_FOR_DAYS).available_at_ms[-1])
    assert reasons(S.evaluate(c, need)) == (R.MISSING_HTF,)
    r = decide(LOWER_FOR_DAYS, need, DOWN_DAYS)
    assert reasons(r) == (R.CONFLICT,) and any(e.name == "htf_trend" for e in r.evidence)
    assert reasons(decide(LOWER_FOR_DAYS, need, UP_DAYS[:2])) in ((R.MISSING_HTF,), (R.WARMUP,))


def test_future_higher_candles_cannot_change_the_decision():
    lower = make(H1, HOUR0, LOWER_FOR_DAYS)
    t = lower.available_at_ms[-1]
    known = sum(1 for k in range(len(UP_DAYS)) if D.floor(HOUR0) + (k + 1) * D.duration_ms + 2000 <= t)
    base = decide(LOWER_FOR_DAYS, cfg(**WIDE), UP_DAYS[:known])
    poisoned = decide(LOWER_FOR_DAYS, cfg(**WIDE), UP_DAYS[:known] + [1e9, 0.5, 1e9][: len(UP_DAYS) - known])
    assert isinstance(base, Signal) and isinstance(poisoned, Signal)
    assert base.indicator_evidence == poisoned.indicator_evidence and base.confidence_score == poisoned.confidence_score
    assert (base.entry_zone_low, base.stop_loss) == (poisoned.entry_zone_low, poisoned.stop_loss)


# ---------- determinism, identity, look-ahead ----------

def test_repeated_evaluation_is_identical_and_ids_are_stable():
    a, b = decide(zigzag()), decide(zigzag())
    assert isinstance(a, Signal) and a == b and a.signal_id == b.signal_id
    assert a.content_fingerprint == b.content_fingerprint
    other_cfg = decide(zigzag(), cfg(reward_risk=3.0))
    assert isinstance(other_cfg, Signal) and other_cfg.signal_id != a.signal_id  # the config hash is part of the id
    assert decide(zigzag(), cfg(config_version=2)).signal_id != a.signal_id  # type: ignore[union-attr]


def test_a_corrected_earlier_candle_changes_provenance_not_identity():
    closes = zigzag()
    fixed = closes[:]
    fixed[3] += 0.01
    a, b = decide(closes), decide(fixed)
    assert isinstance(a, Signal) and isinstance(b, Signal)
    assert a.signal_id == b.signal_id and a.content_fingerprint != b.content_fingerprint
    assert a.source_fingerprints != b.source_fingerprints


def test_prefix_invariance_of_what_the_strategy_reads():
    closes = zigzag(60)
    full = make(H1, HOUR0, closes)
    e3, e6, r5, a3, tr = ema(full, 3), ema(full, 6), rsi(full, 5), atr(full, 3), trend(full, 1, 1)
    for k in range(10, 61, 5):
        c = context(closes[:k])
        got = {o.name: o.value for o in c.indicators}
        assert got == {"ema_3": e3.values[k - 1], "ema_6": e6.values[k - 1], "rsi_5": r5.values[k - 1],
                       "atr_3": a3.values[k - 1]}
        assert c.trend(H1).value == tr.trends[k - 1]
        res = S.evaluate(c, cfg())
        assert res == S.evaluate(context(closes[:k]), cfg())
        assert res.decision_candle_open_ms == full.open_time_ms[k - 1]


def test_as_of_does_not_change_the_decision():
    base = decide(zigzag())
    lower = make(H1, HOUR0, zigzag())
    later = S.evaluate(build_context(build_inputs(lower, cfg()), as_of_ms=lower.available_at_ms[-1] + 1), cfg())
    assert isinstance(base, Signal) and isinstance(later, Signal) and later == base


# ---------- config, metadata, registry ----------

@pytest.mark.parametrize("over", [
    dict(strategy_id="other"), dict(ema_fast=6), dict(ema_fast=7), dict(ema_fast=0), dict(ema_fast=True),
    dict(rsi_lower=80.0, rsi_upper=70.0), dict(rsi_lower=50.0, rsi_upper=50.0), dict(rsi_upper=101.0),
    dict(rsi_lower=-1.0), dict(rsi_lower=float("nan")), dict(atr_stop_multiple=0.0), dict(atr_stop_multiple=-1.0),
    dict(reward_risk=0.0), dict(reward_risk=float("inf")), dict(entry_width_atr=0.0),
    dict(entry_width_atr=4.0), dict(min_score=1.5), dict(min_score=-0.1), dict(min_score=True),
    dict(expiry_bars=0), dict(max_context_age_bars=0), dict(require_higher_timeframe=1), dict(pivot_left=0),
    dict(weights=(("trend", 1.0),)), dict(config_version=0), dict(atr_period=2.0),
])
def test_invalid_config(over):
    with pytest.raises(InvalidConfig):
        cfg(**over)


def test_config_hash_and_strategy_validation():
    assert cfg().config_hash == cfg().config_hash
    base = cfg().config_hash
    for over in (dict(ema_fast=4), dict(rsi_upper=75.0), dict(min_score=0.6), dict(expiry_bars=7),
                 dict(require_higher_timeframe=True), dict(reward_risk=2.5)):
        assert cfg(**over).config_hash != base
    defaults = TrendFollowingConfig("trend_following", "1", 1)
    assert (defaults.ema_fast, defaults.ema_slow, defaults.rsi_period, defaults.rsi_lower, defaults.rsi_upper,
            defaults.atr_period, defaults.atr_stop_multiple, defaults.reward_risk) == (
        20, 50, 14, 50.0, 70.0, 14, 2.0, 2.0)
    with pytest.raises(dataclasses.FrozenInstanceError):
        defaults.ema_fast = 5  # type: ignore[misc]
    S.validate_config(defaults)
    with pytest.raises(InvalidConfig):
        S.validate_config(cfg(strategy_version="2"))
    from tradeplat.strategies.config import StrategyConfig
    with pytest.raises(InvalidConfig):
        S.validate_config(StrategyConfig("trend_following", "1", 1))
    with pytest.raises(InvalidConfig):
        S.evaluate(context(zigzag()), StrategyConfig("trend_following", "1", 1))


def test_metadata_registry_and_explanation():
    m = S.get_metadata()
    assert m.long_only and m.research_baseline and not m.confidence_is_probability
    reg = StrategyRegistry()
    reg.register(S)
    assert reg.get("trend_following", "1") is S and isinstance(context(zigzag()), MarketContext)
    exp = S.explain(context(zigzag()), cfg())
    assert exp is not None and exp.score == pytest.approx(0.75)
    assert exp.confidence_label == "UNCALIBRATED_RESEARCH_SCORE"
    assert len(exp.supporting) == 4 and exp.contradicting == () and len(exp.invalidation_conditions) == 4
    assert S.explain(context(zigzag(4)), cfg()) is None  # warming up
    down = S.explain(context(zigzag(up=-3.0, down=2.0, start=300.0)), cfg())
    assert down is not None and len(down.contradicting) >= 3 and down.score is not None and down.score < 0.75


def test_no_signal_reasons_are_distinct_and_the_unused_alignment_reason_is_ok():
    assert AlignReason.OK.value == "ok" and FAR > 0 and M5 is not H1
    for r in (decide(zigzag(3)), decide([100.0] * 40), decide(zigzag(up=-3.0, down=2.0, start=300.0))):
        assert isinstance(r, NoSignal) and len(set(r.reasons)) == len(r.reasons)
