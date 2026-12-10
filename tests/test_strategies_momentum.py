"""M4.7: the momentum research baseline. Fixture: an accelerating zigzag uptrend (MACD 3/6/3, RSI 8, volume cycle of 5)
where several candles satisfy every gate (k = 15, 19, 20, 24, 35, 39 candles) and the others fail for known reasons."""
import dataclasses
from decimal import Decimal
from types import SimpleNamespace

import pytest

from tests.test_analytics_foundation import candle
from tests.test_analytics_mtf import FAR, H1, HOUR0, M5, make
from tradeplat.analytics.indicators.macd import macd
from tradeplat.analytics.series import Series, build_series
from tradeplat.analytics.structure import Trend
from tradeplat.core.timeframes import Timeframe
from tradeplat.strategies import momentum as momentum_module
from tradeplat.strategies.config import StrategyConfig
from tradeplat.strategies.context import build_context
from tradeplat.strategies.contract import NoSignal, Signal, Stance
from tradeplat.strategies.contract import NoSignalReason as R
from tradeplat.strategies.errors import InvalidConfig, InvalidSignal
from tradeplat.strategies.momentum import Momentum, MomentumConfig, build_inputs
from tradeplat.strategies.registry import StrategyRegistry

D = Timeframe.D1
S = Momentum()
CLOSES: list[float] = []
_v = 100.0
for _i in range(40):
    _v += (0.5 + 0.05 * _i) if _i % 4 else -2.5
    CLOSES.append(round(_v, 2))
VOLS = [10.0 + (i % 5) * 2 for i in range(40)]
K = 20  # a candle on which every gate passes


def cfg(**over) -> MomentumConfig:
    base = dict(strategy_id="momentum", strategy_version="1", config_version=1, macd_fast=3, macd_slow=6,
                macd_signal=3, rsi_period=8, rvol_period=3, atr_period=3, pivot_left=1, pivot_right=1)
    return MomentumConfig(**{**base, **over})


def mk(closes, vols, *, tf=H1, start=HOUR0) -> Series:
    cs = [candle(i, str(c), high=str(c + 0.5), low=str(c - 0.5), volume=str(vols[i]), tf=tf,
                 open_time_ms=start + i * tf.duration_ms) for i, c in enumerate(closes)]
    return build_series(cs, FAR, 2000)


def context(k=K, config=None, *, closes=None, higher=None, as_of=None, tf=H1, start=HOUR0):
    config = config or cfg()
    closes = closes if closes is not None else CLOSES
    lower = mk(closes[:k], VOLS[:k], tf=tf, start=start)
    return build_context(build_inputs(lower, config), None if higher is None else build_inputs(higher, config),
                         as_of_ms=lower.available_at_ms[-1] if as_of is None else as_of)


def decide(k=K, config=None, **kw):
    config = config or cfg()
    return S.evaluate(context(k, config, **kw), config)


def reasons(result):
    assert isinstance(result, NoSignal)
    return result.reasons


def override(ctx, *, indicator=None, trend=None):
    out = ctx
    if indicator:
        name, value = indicator
        out = dataclasses.replace(out, indicators=tuple(
            dataclasses.replace(o, value=value) if o.name == name and o.timeframe == ctx.timeframe else o
            for o in out.indicators))
    if trend is not None:
        out = dataclasses.replace(out, trends=tuple(
            dataclasses.replace(o, value=trend) if o.timeframe == ctx.timeframe else o for o in out.trends))
    return out


def fake_histogram(monkeypatch, prev, now):
    result = SimpleNamespace(histogram=SimpleNamespace(values=(prev, now)))
    monkeypatch.setattr(momentum_module, "macd", lambda *a, **k: result)


# ---------- a valid signal ----------

def test_known_valid_momentum_signal():
    c = context()
    sig = S.evaluate(c, cfg())
    assert isinstance(sig, Signal)
    full = macd(c.lower, 3, 6, 3).histogram.values
    assert full[-1] > 0 and full[-1] > full[-2]
    assert sig.direction.value == "LONG" and sig.confidence_score == pytest.approx(0.65)
    assert sig.expires_at_ms == sig.decision_time_ms + 3 * H1.duration_ms and sig.config_hash == cfg().config_hash
    names = {e.name for e in sig.indicator_evidence}
    assert names == {"macd_histogram", "macd_acceleration", "rsi", "relative_volume", "atr"}
    hist = next(e for e in sig.indicator_evidence if e.name == "macd_histogram")
    accel = next(e for e in sig.indicator_evidence if e.name == "macd_acceleration")
    assert hist.value == full[-1] and accel.value == pytest.approx(full[-1] - full[-2])
    assert [e.name for e in sig.structure_evidence] == ["confirmed_trend"] and sig.contradicting_evidence == ()
    assert all(e.available_at_ms <= sig.decision_time_ms for e in sig.indicator_evidence + sig.structure_evidence)
    stamps = dict(sig.data_timestamps)
    assert stamps["previous_candle_open_ms"] == c.lower.open_time_ms[-2]
    assert stamps["decision_candle_open_ms"] == c.decision_candle_open_ms
    assert sig.source_fingerprints == c.source_fingerprints
    assert len(sig.invalidation_conditions) == 4 and "histogram" in sig.invalidation_conditions[1]
    for k in (15, 19, 24, 35, 39):
        assert isinstance(decide(k), Signal), k


def test_exact_decimal_levels():
    c = context()
    sig = S.evaluate(c, cfg())
    assert isinstance(sig, Signal)
    close, a = Decimal(repr(c.lower.close[-1])), Decimal(repr(c.indicator("atr_3", H1).value))
    assert sig.stop_loss == close - a * 2 and sig.entry_zone_low == close - a * Decimal("0.25") / 2
    assert sig.entry_zone_high == close + a * Decimal("0.25") / 2
    assert sig.take_profit_levels == (close + 2 * (close - sig.stop_loss),) and sig.risk_reward == Decimal("2.0")
    assert sig.stop_loss < sig.entry_zone_low <= sig.entry_zone_high < sig.take_profit_levels[0]
    p = S.calculate_position_parameters(c, cfg())
    assert (p.stop_loss, p.take_profit_levels) == (sig.stop_loss, sig.take_profit_levels)
    other = cfg(atr_stop_multiple=1.5, reward_risk=3.0)
    o = S.evaluate(context(K, other), other)
    assert isinstance(o, Signal) and o.risk_reward == Decimal("3.0")


# ---------- MACD rules ----------

def test_negative_histogram_even_when_rising_is_a_conflict():
    r = decide(14)  # histogram -0.021, up from -0.131
    assert reasons(r) == (R.CONFLICT,)
    by = {e.name: e.stance for e in r.evidence}
    assert by["macd_histogram"] is Stance.CONTRADICTS and by["macd_acceleration"] is Stance.SUPPORTS


def test_positive_but_not_increasing_histogram_is_a_conflict():
    closes = CLOSES[:19] + [101.0]  # histogram 0.083, below the previous 0.141
    h = macd(mk(closes, VOLS[:20]), 3, 6, 3).histogram.values
    assert 0 < h[-1] < h[-2]
    r = decide(20, closes=closes)
    assert reasons(r) == (R.CONFLICT,)
    by = {e.name: e.stance for e in r.evidence}
    assert by["macd_histogram"] is Stance.SUPPORTS and by["macd_acceleration"] is Stance.CONTRADICTS
    assert isinstance(decide(20, closes=CLOSES[:19] + [101.6]), Signal)  # a rise above the previous histogram passes


@pytest.mark.parametrize("prev,now,ok", [(0.1, 0.2, True), (0.1, 0.1, False), (0.1, 0.0, False), (-0.1, 0.0, False),
                                         (-0.2, -0.1, False), (0.0, 1e-9, True), (0.2, 0.1, False)])
def test_histogram_zero_equality_and_ordering(monkeypatch, prev, now, ok):
    fake_histogram(monkeypatch, prev, now)
    r = decide()
    assert isinstance(r, Signal) == ok
    if not ok:
        assert reasons(r) == (R.CONFLICT,)


def test_missing_previous_histogram_is_warmup_never_zero(monkeypatch):
    fake_histogram(monkeypatch, None, 0.1)
    assert reasons(decide()) == (R.WARMUP,)
    fake_histogram(monkeypatch, 0.1, None)
    assert reasons(decide()) == (R.WARMUP,)
    single = SimpleNamespace(histogram=SimpleNamespace(values=(0.1,)))
    monkeypatch.setattr(momentum_module, "macd", lambda *a, **k: single)
    assert reasons(decide()) == (R.WARMUP,)  # a single value: no previous one


# ---------- other gates ----------

def test_rsi_boundaries():
    c = context()
    for value, ok in ((54.999, False), (55.0, True), (75.0, True), (75.001, False)):
        r = S.evaluate(override(c, indicator=("rsi_8", value)), cfg())
        assert isinstance(r, Signal) == ok, value
        if not ok:
            assert reasons(r) == (R.CONFLICT,)
    assert isinstance(decide(K, cfg(rsi_lower=60.0, rsi_upper=70.0)), Signal)
    assert reasons(decide(K, cfg(rsi_lower=70.0, rsi_upper=80.0))) == (R.CONFLICT,)


def test_relative_volume_below_at_above():
    c = context()
    for value, ok in ((1.1999999, False), (1.2, True), (1.2000001, True)):
        r = S.evaluate(override(c, indicator=("relative_volume_3", value)), cfg())
        assert isinstance(r, Signal) == ok, value
        if not ok:
            assert reasons(r) == (R.CONFLICT,)
    assert reasons(decide(16)) == (R.CONFLICT,)  # the natural fixture candle with weak volume (rvol 0.62)


def test_structure_up_range_down():
    c = context()
    for t in (Trend.UP, Trend.RANGE):
        sig = S.evaluate(override(c, trend=t), cfg())
        assert isinstance(sig, Signal) and sig.confidence_score == pytest.approx(0.65)
    r = S.evaluate(override(c, trend=Trend.DOWN), cfg())
    assert reasons(r) == (R.REGIME_FILTER,)
    assert any(e.name == "confirmed_trend" and e.stance is Stance.CONTRADICTS for e in r.evidence)


def test_zero_atr_and_invalid_levels():
    assert reasons(S.evaluate(override(context(), indicator=("atr_3", 0.0)), cfg())) == (R.INVALID_LEVELS,)
    big = cfg(atr_stop_multiple=1000.0)
    assert reasons(decide(K, big)) == (R.INVALID_LEVELS,)
    with pytest.raises(InvalidSignal):
        S.calculate_position_parameters(context(K, big), big)


def test_warmup_missing_and_stale_context():
    assert reasons(decide(3)) == (R.WARMUP,)
    assert reasons(decide(8)) == (R.WARMUP,)  # MACD histogram not yet defined twice
    lower = mk(CLOSES[:K], VOLS[:K])
    t = lower.available_at_ms[-1]
    assert reasons(S.evaluate(build_context(type(build_inputs(lower, cfg()))(lower), as_of_ms=t), cfg())) == (
        R.UNKNOWN_CONTEXT,)
    inputs = build_inputs(lower, cfg())
    assert isinstance(S.evaluate(build_context(inputs, as_of_ms=t + 2 * H1.duration_ms), cfg()), Signal)
    assert reasons(S.evaluate(build_context(inputs, as_of_ms=t + 2 * H1.duration_ms + 1), cfg())) == (R.STALE,)


def test_score_threshold():
    assert isinstance(decide(K, cfg(min_score=0.64)), Signal)
    r = decide(K, cfg(min_score=0.66))
    assert reasons(r) == (R.BELOW_THRESHOLD,) and len(r.evidence) == 6


# ---------- higher timeframe ----------

DAY0 = D.floor(HOUR0)
LOWER_START = DAY0 + 12 * D.duration_ms


def daily(kind):
    v, out = 100.0, []
    for i in range(12):
        v += 6.0 if i % 3 else -3.0
        out.append(round(v, 2))
    return out if kind == "up" else [round(600.0 - x, 2) for x in out]


def with_htf(kind, config=None):
    higher = None if kind is None else make(D, DAY0, daily(kind))
    return decide(K, config, higher=higher, tf=M5, start=LOWER_START)


def test_optional_and_required_higher_timeframe():
    assert isinstance(with_htf(None), Signal)
    up = with_htf("up")
    assert isinstance(up, Signal) and up.confidence_score == pytest.approx(0.75)
    down = with_htf("down")  # contradicts but does not gate when optional
    assert isinstance(down, Signal) and down.confidence_score == pytest.approx(0.65)
    assert [e.name for e in down.contradicting_evidence] == ["htf_trend"]
    need = cfg(require_higher_timeframe=True)
    assert isinstance(with_htf("up", need), Signal)
    assert reasons(with_htf(None, need)) == (R.MISSING_HTF,)
    r = with_htf("down", need)
    assert reasons(r) == (R.CONFLICT,) and any(e.name == "htf_trend" and e.value == "down" for e in r.evidence)
    short = make(D, DAY0, daily("up")[:2])
    assert reasons(decide(K, need, higher=short, tf=M5, start=LOWER_START)) in ((R.MISSING_HTF,), (R.WARMUP,))


def test_future_higher_candles_cannot_change_the_decision():
    base = decide(K, higher=make(D, DAY0, daily("up")), tf=M5, start=LOWER_START)
    poisoned = decide(K, higher=make(D, DAY0, daily("up") + [1e9, 0.5]), tf=M5, start=LOWER_START)
    assert isinstance(base, Signal) and isinstance(poisoned, Signal)
    assert base.indicator_evidence == poisoned.indicator_evidence
    assert base.take_profit_levels == poisoned.take_profit_levels


# ---------- determinism, provenance, look-ahead ----------

def test_determinism_identity_and_corrected_candle():
    a, b = decide(), decide()
    assert isinstance(a, Signal) and a == b and a.signal_id == b.signal_id
    assert a.logical_key is None  # candle-based identity
    other = decide(K, cfg(reward_risk=3.0))
    assert isinstance(other, Signal) and other.signal_id != a.signal_id
    fixed = list(CLOSES)
    fixed[3] += 0.01
    c = decide(K, closes=fixed)
    assert isinstance(c, Signal) and c.signal_id == a.signal_id and c.content_fingerprint != a.content_fingerprint
    assert c.source_fingerprints != a.source_fingerprints


def test_prefix_invariance_and_as_of():
    full = macd(mk(CLOSES, VOLS), 3, 6, 3).histogram.values
    for k in range(12, 41):
        c = context(k)
        sig = S.evaluate(c, cfg())
        assert sig == S.evaluate(context(k), cfg())
        o = S._observe(c, cfg())
        assert o is not None and (o.hist, o.prev_hist) == (full[k - 1], full[k - 2])  # bit-exact, later candles unused
        assert c.decision_candle_open_ms == HOUR0 + (k - 1) * H1.duration_ms
    lower = mk(CLOSES[:K], VOLS[:K])
    later = S.evaluate(build_context(build_inputs(lower, cfg()), as_of_ms=lower.available_at_ms[-1] + 1), cfg())
    assert later == decide()


# ---------- config, metadata, registry ----------

@pytest.mark.parametrize("over", [
    dict(strategy_id="other"), dict(macd_fast=6), dict(macd_fast=7), dict(macd_fast=0), dict(macd_signal=0),
    dict(macd_slow=True), dict(rsi_lower=75.0, rsi_upper=55.0), dict(rsi_lower=60.0, rsi_upper=60.0),
    dict(rsi_upper=101.0), dict(rsi_lower=float("nan")), dict(rvol_period=0), dict(min_relative_volume=0.0),
    dict(min_relative_volume=float("inf")), dict(atr_stop_multiple=0.0), dict(reward_risk=-2.0),
    dict(entry_width_atr=0.0), dict(entry_width_atr=5.0), dict(min_score=1.2), dict(min_score=False),
    dict(expiry_bars=0), dict(max_context_age_bars=0), dict(require_higher_timeframe=1), dict(pivot_left=0),
    dict(weights=()), dict(config_version=0), dict(atr_period=1.5),
])
def test_invalid_config(over):
    with pytest.raises(InvalidConfig):
        cfg(**over)


def test_defaults_hash_metadata_registry_and_explanation():
    d = MomentumConfig("momentum", "1", 1)
    assert (d.macd_fast, d.macd_slow, d.macd_signal, d.rsi_period, d.rsi_lower, d.rsi_upper, d.rvol_period,
            d.min_relative_volume, d.atr_period, d.atr_stop_multiple, d.reward_risk, d.entry_width_atr, d.min_score,
            d.expiry_bars, d.max_context_age_bars, d.require_higher_timeframe) == (
        12, 26, 9, 14, 55.0, 75.0, 20, 1.2, 14, 2.0, 2.0, 0.25, 0.60, 3, 2, False)
    base = cfg().config_hash
    for over in (dict(macd_signal=4), dict(rsi_lower=56.0), dict(min_relative_volume=1.3), dict(expiry_bars=4),
                 dict(require_higher_timeframe=True), dict(reward_risk=2.5)):
        assert cfg(**over).config_hash != base
    with pytest.raises(dataclasses.FrozenInstanceError):
        d.macd_fast = 5  # type: ignore[misc]
    with pytest.raises(InvalidConfig):
        S.validate_config(StrategyConfig("momentum", "1", 1))
    with pytest.raises(InvalidConfig):
        S.validate_config(cfg(strategy_version="2"))
    m = S.get_metadata()
    assert m.long_only and m.research_baseline and not m.confidence_is_probability
    reg = StrategyRegistry()
    reg.register(S)
    assert reg.get("momentum", "1") is S
    exp = S.explain(context(), cfg())
    assert exp is not None and exp.score == pytest.approx(0.65) and len(exp.supporting) == 6
    assert exp.confidence_label == "UNCALIBRATED_RESEARCH_SCORE" and len(exp.invalidation_conditions) == 4
    assert S.explain(context(3), cfg()) is None
    rejected = S.explain(context(14), cfg())
    assert rejected is not None and any(e.name == "macd_histogram" for e in rejected.contradicting)
