"""M4.6: the breakout research baseline on hand-built fixtures.

Fixture (H1, high = close + .5, low = close - .5): a resistance zone near 12.5 (boundary 13.5 once its tolerance
settles), then a close of 13.8 at index 9 on double volume: a confirmed UP breakout."""
import dataclasses
from decimal import Decimal

import pytest

from tests.test_analytics_foundation import candle
from tests.test_analytics_mtf import FAR, H1, HOUR0, M5, make
from tradeplat.analytics.series import Series, build_series
from tradeplat.analytics.structure import BreakoutEventKind, Direction, Trend, breakout_events
from tradeplat.core.timeframes import Timeframe
from tradeplat.strategies.breakout import STREAM, Breakout, BreakoutConfig, build_inputs
from tradeplat.strategies.config import StrategyConfig
from tradeplat.strategies.context import build_context
from tradeplat.strategies.contract import NoSignal, Signal, Stance
from tradeplat.strategies.contract import NoSignalReason as R
from tradeplat.strategies.errors import InvalidConfig, InvalidSignal
from tradeplat.strategies.registry import StrategyRegistry

D = Timeframe.D1
S = Breakout()
CLOSES = [10, 12, 10, 11.8, 10.2, 12, 10.5, 11, 11.5, 13.8, 14.0, 14.2, 14.4, 14.6, 14.8]
VOLS = [10] * 9 + [20 * 2 ** i for i in range(6)]  # keeps relative volume high for several candles


def cfg(**over) -> BreakoutConfig:
    base = dict(strategy_id="breakout", strategy_version="1", config_version=1, rvol_period=3, atr_period=3,
                pivot_left=1, pivot_right=1, zone_atr_period=1)
    return BreakoutConfig(**{**base, **over})


def mk(closes, vols=None, *, tf=H1, start=HOUR0, highs=None) -> Series:
    vols = vols if vols is not None else VOLS
    cs = []
    for i, c in enumerate(closes):
        high = (highs or {}).get(i, c + 0.5)
        cs.append(candle(i, str(c), high=str(high), low=str(c - 0.5), volume=str(vols[i]), tf=tf,
                         open_time_ms=start + i * tf.duration_ms))
    return build_series(cs, FAR, 2000)


def context(k=10, config=None, *, closes=None, vols=None, higher=None, as_of=None, tf=H1, start=HOUR0, highs=None):
    config = config or cfg()
    closes = [float(c) for c in (closes if closes is not None else CLOSES)]
    vols = vols if vols is not None else VOLS
    lower = mk(closes[:k], vols[:k], tf=tf, start=start, highs=highs)
    return build_context(build_inputs(lower, config), None if higher is None else build_inputs(higher, config),
                         as_of_ms=lower.available_at_ms[-1] if as_of is None else as_of)


def decide(k=10, config=None, **kw):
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


# ---------- a valid breakout ----------

def test_valid_upward_breakout_signal():
    c = context(10)
    sig = S.evaluate(c, cfg())
    assert isinstance(sig, Signal)
    event = next(e for e in breakout_events(mk([float(x) for x in CLOSES]), 1, 1, 1, 0.5, 5)
                 if e.kind is BreakoutEventKind.BREAKOUT)
    assert (event.direction, event.index, event.breakout_id) == (Direction.UP, 9, "z0:up:b9")
    assert sig.confidence_score == pytest.approx(0.70) and sig.direction.value == "LONG"
    assert sig.expires_at_ms == sig.decision_time_ms + 3 * H1.duration_ms
    origin = min(z.pivot_open_ms for z in c.events_of("zone_events", H1).events if z.zone_id == event.zone_id)
    assert sig.logical_key == f"breakout:up:{event.open_time_ms}:{origin}:{event.level!r}"
    be = next(e for e in sig.structure_evidence if e.name == "breakout_event")
    assert be.value == event.event_id and be.source_candle_open_ms == event.open_time_ms
    assert be.available_at_ms == event.available_at_ms <= sig.decision_time_ms  # the original availability is kept
    assert {e.name for e in sig.indicator_evidence} == {"relative_volume", "confirmed_trend", "atr"}
    stamps = dict(sig.data_timestamps)
    assert stamps["breakout_open_ms"] == event.open_time_ms
    assert stamps["breakout_available_at_ms"] == event.available_at_ms
    assert stamps["decision_time_ms"] == c.decision_time_ms and sig.source_fingerprints == c.source_fingerprints
    assert sig.contradicting_evidence == () and len(sig.invalidation_conditions) == 4
    assert "failed breakout" in sig.invalidation_conditions[0] and "turns DOWN" in sig.invalidation_conditions[2]


def test_exact_decimal_levels():
    c = context(10)
    sig = S.evaluate(c, cfg())
    assert isinstance(sig, Signal)
    close, a = Decimal(repr(c.lower.close[-1])), Decimal(repr(c.indicator("atr_3", H1).value))
    assert sig.stop_loss == close - a * 2 and sig.entry_zone_low == close - a * Decimal("0.25") / 2
    assert sig.entry_zone_high == close + a * Decimal("0.25") / 2
    assert sig.take_profit_levels == (close + 2 * (close - sig.stop_loss),) and sig.risk_reward == Decimal("2.0")
    assert sig.stop_loss < sig.entry_zone_low <= sig.entry_zone_high < sig.take_profit_levels[0]
    assert all(isinstance(x, Decimal) for x in (sig.entry_zone_low, sig.stop_loss, sig.risk_reward))
    p = S.calculate_position_parameters(c, cfg())
    assert (p.stop_loss, p.take_profit_levels, p.risk_reward) == (sig.stop_loss, sig.take_profit_levels,
                                                                  sig.risk_reward)
    wide = cfg(atr_stop_multiple=1.5, reward_risk=3.0)
    w = S.evaluate(context(10, wide), wide)
    assert isinstance(w, Signal) and w.risk_reward == Decimal("3.0")


# ---------- trigger rules ----------

def test_no_breakout_yet_is_no_setup():
    assert reasons(decide(9)) == (R.NO_SETUP,)
    assert reasons(decide(8)) == (R.NO_SETUP,)


def test_wick_only_and_boundary_equality_are_not_breakouts():
    event = next(e for e in breakout_events(mk([float(x) for x in CLOSES]), 1, 1, 1, 0.5, 5)
                 if e.kind is BreakoutEventKind.BREAKOUT)
    wick = decide(10, highs={9: 30.0}, closes=CLOSES[:9] + [13.4] + CLOSES[10:])  # high far above, close inside
    assert reasons(wick) == (R.NO_SETUP,)
    on_boundary = decide(10, closes=CLOSES[:9] + [event.boundary] + CLOSES[10:])
    assert reasons(on_boundary) == (R.NO_SETUP,)
    just_above = decide(10, closes=CLOSES[:9] + [event.boundary + 0.01] + CLOSES[10:])
    assert isinstance(just_above, Signal)


def test_downward_breakout_is_refused():
    mirror = [30 - c for c in CLOSES]
    r = decide(10, closes=mirror)
    assert isinstance(r, NoSignal) and R.CONFLICT in r.reasons
    ev = next(e for e in r.evidence if e.name == "breakout_event")
    assert ev.stance is Stance.CONTRADICTS and ev.value.endswith(":breakout") and ":down:" in ev.value


def test_same_breakout_keeps_its_identity_and_freshness_has_a_boundary():
    first = decide(10)
    assert isinstance(first, Signal)
    for k in (11, 12):  # ages 1 and 2 (the maximum)
        again = decide(k)
        assert isinstance(again, Signal) and again.signal_id == first.signal_id
        assert again.logical_key == first.logical_key and again.content_fingerprint != first.content_fingerprint
        assert again.decision_time_ms > first.decision_time_ms
        assert dict(again.data_timestamps)["breakout_open_ms"] == dict(first.data_timestamps)["breakout_open_ms"]
    assert reasons(decide(13)) == (R.STALE,)  # age 3 > 2
    longer = cfg(max_breakout_age_bars=3)
    assert isinstance(decide(13, longer), Signal) and reasons(decide(14, longer)) == (R.STALE,)
    zero = cfg(max_breakout_age_bars=0)
    assert isinstance(decide(10, zero), Signal) and reasons(decide(11, zero)) == (R.STALE,)


# ---------- outcomes: known now versus later ----------

FAIL_CLOSES = CLOSES[:10] + [13.0, 12.5, 12.0, 12.0, 12.0]  # falls back inside the zone at index 10


def test_failed_breakout_known_now_rejects_but_later_failure_cannot_change_the_past():
    at_decision = decide(10, closes=FAIL_CLOSES)
    assert isinstance(at_decision, Signal)
    assert at_decision == decide(10)  # identical to the run where the breakout never fails: no future leakage
    after = decide(11, closes=FAIL_CLOSES)
    assert isinstance(after, NoSignal) and R.CONFLICT in after.reasons
    failed = next(e for e in after.evidence if e.name == "breakout_failed")
    assert failed.stance is Stance.CONTRADICTS and failed.value.endswith(":failed")
    # a recent outcome event is not a fresh breakout: the breakout itself is too old by index 12
    assert reasons(decide(13, closes=FAIL_CLOSES)) == (R.STALE,)


def test_continuation_known_now_versus_later():
    short = cfg(horizon=2, max_breakout_age_bars=5)  # continuation event at index 11
    assert isinstance(decide(11, short), Signal)  # index 10 is the last known candle: still pending
    r = decide(12, short)
    assert reasons(r) == (R.STALE,)
    assert any(e.name == "breakout_confirmed_continuation" and e.stance is Stance.NEUTRAL for e in r.evidence)


# ---------- gates ----------

def test_relative_volume_threshold_below_at_above():
    c = context(10)
    for value, ok in ((1.4999999, False), (1.5, True), (1.5000001, True)):
        r = S.evaluate(override(c, indicator=("relative_volume_3", value)), cfg())
        assert isinstance(r, Signal) == ok, value
        if not ok:
            assert reasons(r) == (R.CONFLICT,) and any(
                e.name == "relative_volume" and e.stance is Stance.CONTRADICTS for e in r.evidence)
    assert reasons(decide(10, vols=[10] * 15)) == (R.CONFLICT,)  # no volume surge at the breakout
    assert isinstance(decide(10, cfg(min_relative_volume=1.9)), Signal)


def test_trend_up_range_down():
    c = context(10)
    for t in (Trend.UP, Trend.RANGE):
        sig = S.evaluate(override(c, trend=t), cfg())
        assert isinstance(sig, Signal) and sig.confidence_score == pytest.approx(0.70)
    r = S.evaluate(override(c, trend=Trend.DOWN), cfg())
    assert reasons(r) == (R.REGIME_FILTER,)
    assert any(e.name == "confirmed_trend" and e.stance is Stance.CONTRADICTS for e in r.evidence)


def test_zero_atr_and_invalid_levels():
    c = context(10)
    r = S.evaluate(override(c, indicator=("atr_3", 0.0)), cfg())
    assert reasons(r) == (R.INVALID_LEVELS,)
    big = cfg(atr_stop_multiple=1000.0)
    assert reasons(decide(10, big)) == (R.INVALID_LEVELS,)
    with pytest.raises(InvalidSignal):
        S.calculate_position_parameters(context(10, big), big)


def test_warmup_missing_context_and_stale_context():
    assert reasons(decide(3)) == (R.WARMUP,)
    lower = mk([float(c) for c in CLOSES[:10]], VOLS[:10])
    t = lower.available_at_ms[-1]
    none = build_context(build_inputs(lower, cfg()).__class__(lower), as_of_ms=t)
    assert reasons(S.evaluate(none, cfg())) == (R.UNKNOWN_CONTEXT,)
    no_stream = dataclasses.replace(build_inputs(lower, cfg()), event_streams=())
    assert reasons(S.evaluate(build_context(no_stream, as_of_ms=t), cfg())) == (R.UNKNOWN_CONTEXT,)
    inputs = build_inputs(lower, cfg())
    assert isinstance(S.evaluate(build_context(inputs, as_of_ms=t + 2 * H1.duration_ms), cfg()), Signal)
    assert reasons(S.evaluate(build_context(inputs, as_of_ms=t + 2 * H1.duration_ms + 1), cfg())) == (R.STALE,)


def test_score_threshold():
    assert isinstance(decide(10, cfg(min_score=0.69)), Signal)
    r = decide(10, cfg(min_score=0.71))
    assert reasons(r) == (R.BELOW_THRESHOLD,) and len(r.evidence) == 4


# ---------- higher timeframe ----------

def daily(closes_pattern):
    v, out = closes_pattern
    res = []
    for i in range(12):
        v += 6.0 if i % 3 else -3.0
        res.append(round(v, 2))
    return res if out == "up" else [round(600.0 - x, 2) for x in res]


DAY0 = D.floor(HOUR0)
LOWER_START = DAY0 + 12 * D.duration_ms  # five-minute candles that start right after the 12th daily candle closes


def with_htf(kind, config=None, **kw):
    config = config or cfg()
    higher = None if kind is None else make(D, DAY0, daily((100.0, kind)))
    return decide(10, config, higher=higher, tf=M5, start=LOWER_START, **kw)


def test_optional_higher_timeframe():
    assert isinstance(with_htf(None), Signal)
    up = with_htf("up")
    assert isinstance(up, Signal) and up.confidence_score == pytest.approx(0.80)
    down = with_htf("down")  # contradicts, not a gate when optional
    assert isinstance(down, Signal) and down.confidence_score == pytest.approx(0.70)
    assert [e.name for e in down.contradicting_evidence] == ["htf_trend"]


def test_required_higher_timeframe():
    need = cfg(require_higher_timeframe=True)
    assert isinstance(with_htf("up", need), Signal)
    assert reasons(with_htf(None, need)) == (R.MISSING_HTF,)
    r = with_htf("down", need)
    assert reasons(r) == (R.CONFLICT,) and any(e.name == "htf_trend" and e.value == "down" for e in r.evidence)
    short = make(D, DAY0, daily((100.0, "up"))[:2])
    assert reasons(decide(10, need, higher=short, tf=M5, start=LOWER_START)) in ((R.MISSING_HTF,), (R.WARMUP,))


def test_future_higher_candles_cannot_change_the_decision():
    full = daily((100.0, "up"))
    known = make(D, DAY0, full)  # all 12 days are closed before the lower series starts
    base = decide(10, higher=known, tf=M5, start=LOWER_START)
    extra = make(D, DAY0, full + [1e9, 0.5])  # later days that are not yet closed at the decision time
    poisoned = decide(10, higher=extra, tf=M5, start=LOWER_START)
    assert isinstance(base, Signal) and isinstance(poisoned, Signal)
    assert base.indicator_evidence == poisoned.indicator_evidence
    assert base.take_profit_levels == poisoned.take_profit_levels


# ---------- determinism, provenance, look-ahead ----------

def test_determinism_and_config_sensitivity():
    a, b = decide(10), decide(10)
    assert isinstance(a, Signal) and a == b and a.content_fingerprint == b.content_fingerprint
    other = decide(10, cfg(reward_risk=3.0))
    assert isinstance(other, Signal) and other.signal_id != a.signal_id  # the config hash is part of the id


def test_corrected_earlier_candle_changes_provenance_not_identity():
    fixed = list(CLOSES)
    fixed[3] = 11.81
    a, b = decide(10), decide(10, closes=fixed)
    assert isinstance(a, Signal) and isinstance(b, Signal)
    assert a.signal_id == b.signal_id and a.content_fingerprint != b.content_fingerprint
    assert a.source_fingerprints != b.source_fingerprints


def test_prefix_invariance_of_context_and_events():
    full = mk([float(c) for c in CLOSES])
    all_events = breakout_events(full, 1, 1, 1, 0.5, 5)
    for k in range(5, len(CLOSES) + 1):
        c = context(k)
        got = c.events_of(STREAM, H1).events
        assert got == tuple(e for e in all_events if e.available_at_ms <= c.decision_time_ms), k
        assert c.decision_candle_open_ms == full.open_time_ms[k - 1]
        assert S.evaluate(c, cfg()) == S.evaluate(context(k), cfg())
    later = S.evaluate(build_context(build_inputs(mk([float(c) for c in CLOSES[:10]], VOLS[:10]), cfg()),
                                     as_of_ms=FAR), cfg())
    assert reasons(later) == (R.STALE,)  # a far later as_of only makes it stale, it never adds information


# ---------- config, metadata, registry ----------

@pytest.mark.parametrize("over", [
    dict(strategy_id="other"), dict(rvol_period=0), dict(rvol_period=True), dict(min_relative_volume=0.0),
    dict(min_relative_volume=float("nan")), dict(atr_stop_multiple=0.0), dict(reward_risk=-1.0),
    dict(entry_width_atr=0.0), dict(entry_width_atr=5.0), dict(expiry_bars=0), dict(max_context_age_bars=0),
    dict(max_breakout_age_bars=-1), dict(max_breakout_age_bars=True), dict(max_breakout_age_bars=1.5),
    dict(min_score=1.1), dict(min_score=True), dict(require_higher_timeframe=1), dict(zone_tolerance_atr=-0.1),
    dict(zone_tolerance_atr=float("inf")), dict(horizon=0), dict(zone_atr_period=0), dict(pivot_left=0),
    dict(weights=()), dict(config_version=0),
])
def test_invalid_config(over):
    with pytest.raises(InvalidConfig):
        cfg(**over)


def test_defaults_hash_metadata_registry_and_explanation():
    d = BreakoutConfig("breakout", "1", 1)
    assert (d.rvol_period, d.min_relative_volume, d.atr_period, d.atr_stop_multiple, d.reward_risk,
            d.entry_width_atr, d.expiry_bars, d.max_context_age_bars, d.max_breakout_age_bars, d.min_score,
            d.require_higher_timeframe) == (20, 1.5, 14, 2.0, 2.0, 0.25, 3, 2, 2, 0.60, False)
    base = cfg().config_hash
    for over in (dict(min_relative_volume=1.6), dict(max_breakout_age_bars=1), dict(horizon=6), dict(expiry_bars=4),
                 dict(zone_tolerance_atr=0.6), dict(require_higher_timeframe=True)):
        assert cfg(**over).config_hash != base
    with pytest.raises(dataclasses.FrozenInstanceError):
        d.horizon = 9  # type: ignore[misc]
    with pytest.raises(InvalidConfig):
        S.validate_config(StrategyConfig("breakout", "1", 1))
    with pytest.raises(InvalidConfig):
        S.validate_config(cfg(strategy_version="2"))
    m = S.get_metadata()
    assert m.long_only and m.research_baseline and not m.confidence_is_probability
    reg = StrategyRegistry()
    reg.register(S)
    assert reg.get("breakout", "1") is S
    exp = S.explain(context(10), cfg())
    assert exp is not None and exp.score == pytest.approx(0.70) and len(exp.supporting) == 4
    assert exp.confidence_label == "UNCALIBRATED_RESEARCH_SCORE" and len(exp.invalidation_conditions) == 4
    assert S.explain(context(9), cfg()) is None and S.explain(context(3), cfg()) is None
    assert make is not None and ":breakout" in next(e for e in exp.supporting if e.name == "breakout_event").value


# ---------- M4.8: identity collisions and candidate selection ----------

def _obs(k=10):
    return S._observe(context(k), cfg())


def test_same_level_zones_get_distinct_keys_and_prefixes_keep_the_key():
    o = _obs()
    ev = next(e for e in o.events if e.kind is BreakoutEventKind.BREAKOUT)
    z = next(z for z in o.zones if z.zone_id == ev.zone_id)
    twin = dataclasses.replace(z, zone_id=ev.zone_id + 7, pivot_open_ms=z.pivot_open_ms + H1.duration_ms)
    twin_ev = dataclasses.replace(ev, zone_id=twin.zone_id)  # same candle, same level, another zone
    both = dataclasses.replace(o, zones=o.zones + (twin,))
    assert S._logical_key(both, ev) != S._logical_key(both, twin_ev)
    assert S._logical_key(dataclasses.replace(o, zones=()), ev) is None  # unknown origin: fail closed
    a, b = S.evaluate(context(10), cfg()), S.evaluate(context(11), cfg())
    assert isinstance(a, Signal) and isinstance(b, Signal) and a.logical_key == b.logical_key


def test_unknown_zone_origin_is_no_signal(monkeypatch):
    monkeypatch.setattr(Breakout, "_logical_key", staticmethod(lambda o, e: None))
    assert reasons(decide(10)) == (R.UNKNOWN_CONTEXT,)


def test_newer_ended_breakout_does_not_hide_an_older_live_one():
    c = context(10)
    o = S._observe(c, cfg())
    old = next(e for e in o.events if e.kind is BreakoutEventKind.BREAKOUT)
    newer = dataclasses.replace(old, breakout_id="z9:up:b10", event_id="z9:up:b10:breakout", zone_id=9,
                                index=old.index + 1, open_time_ms=old.open_time_ms + H1.duration_ms)
    ended = dataclasses.replace(newer, event_id="z9:up:b10:failed", kind=BreakoutEventKind.FAILED)
    picked, why = S._candidate(c, cfg(), dataclasses.replace(o, events=o.events + (newer, ended)))
    assert picked == old and not why
    picked, why = S._candidate(c, cfg(), dataclasses.replace(o, events=o.events + (newer,)))
    assert picked == newer  # a newer LIVE setup is the candidate; the older one lives on in its lifecycle
    twin = dataclasses.replace(newer, breakout_id="z8:up:b10", event_id="z8:up:b10:breakout", zone_id=8)
    picked, why = S._candidate(c, cfg(), dataclasses.replace(o, events=o.events + (newer, twin)))
    assert picked is None and why == {R.CONFLICT}  # two simultaneous live setups: ambiguous


def test_front_truncation_changes_the_key_which_is_a_documented_limit():
    def key(drop):
        cl, vo = CLOSES[drop:10], VOLS[drop:10]
        r = S.evaluate(context(len(cl), closes=cl, vols=vo, start=HOUR0 + drop * H1.duration_ms), cfg())
        assert isinstance(r, Signal)
        return r.logical_key

    assert key(0) == key(0)  # deterministic
    assert key(1) != key(0) and key(1) == key(2)  # a shorter history regroups the pivots: another zone origin and level
    # while later candles and a corrected earlier candle do not change the logical key
    assert S.evaluate(context(10), cfg()).logical_key == S.evaluate(context(12), cfg()).logical_key
