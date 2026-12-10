"""M3.5: pivots, trend, zones (append-only), BOS / CHoCH. Hand-built paths with the answers worked out by hand;
breakouts and failed breakouts are not implemented (undecided lifecycle) so they are not tested."""
import random

import pytest

from tests.test_analytics_foundation import NOW, candle
from tradeplat.analytics.errors import InvalidParameter
from tradeplat.analytics.series import Series, build_series
from tradeplat.analytics.structure import (
    BreakoutEventKind,
    BreakoutStatus,
    Direction,
    PivotKind,
    StructureEventKind,
    Trend,
    ZoneKind,
    breakout_events,
    find_pivots,
    structure_events,
    trend,
    zone_events,
)


def path(vs: list[float]) -> Series:
    """high = v + .5, low = v - .5, close = v."""
    return build_series([candle(i, str(v), high=str(v + 0.5), low=str(v - 0.5)) for i, v in enumerate(vs)], NOW)


def rows(hlc: list[tuple[float, float, float]]) -> Series:
    return build_series([candle(i, str(c), high=str(h), low=str(lo)) for i, (h, lo, c) in enumerate(hlc)], NOW)


def highs(vs: list[float]) -> Series:
    """Only the highs matter: lows are half the high, closes in between."""
    return rows([(v, v / 2, v * 0.75) for v in vs])


UP = [10, 12, 9, 13, 10, 14, 11, 15, 12]
DOWN = [14, 11, 13, 10, 12, 9, 11, 8, 10]
EXPANDING = [10, 12, 9, 13, 8, 14, 7]
EQUAL_HIGHS = [10, 12, 9, 12, 8, 12, 7]
EQUAL_BOTH = [10, 12, 9, 12, 9, 12, 9]


# ---------- pivots ----------

def test_swing_high_example_and_confirmation_times():
    s = highs([1, 2, 5, 2, 1])
    (p,) = [p for p in find_pivots(s) if p.kind is PivotKind.HIGH]
    assert (p.index, p.price, p.confirmed_index) == (2, 5, 4)
    assert p.pivot_open_ms == s.open_time_ms[2] and p.confirmed_at_ms == s.available_at_ms[4]
    assert p.confirmed_at_ms > p.pivot_open_ms


def test_pivot_is_not_published_before_its_right_window_closes():
    vals = [1, 2, 5, 2, 1, 1]
    assert [p for p in find_pivots(highs(vals[:4])) if p.kind is PivotKind.HIGH] == []  # bar 4 not yet closed
    assert len([p for p in find_pivots(highs(vals[:5])) if p.kind is PivotKind.HIGH]) == 1


def test_equal_extremes_earliest_wins():
    found = [p for p in find_pivots(highs([1, 2, 5, 5, 1, 1])) if p.kind is PivotKind.HIGH]
    assert [p.index for p in found] == [2]
    lows = [p for p in find_pivots(rows([(9, v, v) for v in [9, 8, 3, 3, 8, 9]])) if p.kind is PivotKind.LOW]
    assert [p.index for p in lows] == [2]


def test_swing_low_and_custom_windows():
    s = rows([(10, v, v) for v in [9, 8, 7, 3, 7, 8, 9]])
    assert [(p.kind, p.index, p.confirmed_index) for p in find_pivots(s, 3, 3) if p.kind is PivotKind.LOW] == \
        [(PivotKind.LOW, 3, 6)]
    assert find_pivots(s, 4, 3) == ()  # not enough bars on the left


def test_insufficient_history_and_flat_series():
    assert find_pivots(highs([1, 2, 3, 2])) == ()  # fewer than left + right + 1 bars
    assert find_pivots(path([5.0] * 12)) == ()  # equal everywhere: never strictly greater on the left


@pytest.mark.parametrize("bad", [0, -1, 1.5, True, None])
def test_bad_windows(bad):
    s = path(UP)
    for fn in (find_pivots, trend, structure_events, zone_events):
        with pytest.raises(InvalidParameter):
            fn(s, bad)
        with pytest.raises(InvalidParameter):
            fn(s, 1, bad)


def random_series(seed: int, n: int) -> Series:
    r = random.Random(seed)  # noqa: S311
    v, out = 100.0, []
    for _ in range(n):
        v = max(10.0, v + r.uniform(-3, 3))
        out.append((round(v + r.uniform(0, 1), 3), round(v - r.uniform(0, 1), 3), round(v, 3)))
    return rows(out)


def test_pivot_prefix_invariance():
    full_series = random_series(1, 120)
    full = find_pivots(full_series)
    assert len(full) > 10
    for k in range(1, 121):
        prefix = rows([(float(h), float(lo), float(c)) for h, lo, c in zip(
            full_series.high[:k], full_series.low[:k], full_series.close[:k], strict=True)])
        assert find_pivots(prefix) == tuple(p for p in full if p.confirmed_index < k)


# ---------- trend ----------

def test_trend_up_down_range_undefined():
    up = trend(path(UP), 1, 1).trends
    assert up[:5] == (Trend.UNDEFINED,) * 5 and up[5:] == (Trend.UP,) * 4
    down = trend(path(DOWN), 1, 1).trends
    assert down[:5] == (Trend.UNDEFINED,) * 5 and down[5:] == (Trend.DOWN,) * 4
    exp = trend(path(EXPANDING), 1, 1).trends  # highs rise, lows fall
    assert exp[4] is Trend.UNDEFINED and exp[5:] == (Trend.RANGE,) * 2
    assert set(trend(path([1, 2, 3]), 1, 1).trends) == {Trend.UNDEFINED}


def test_equal_highs_or_lows_are_neither_rising_nor_falling():
    assert trend(path(EQUAL_HIGHS), 1, 1).trends[-1] is Trend.RANGE  # highs equal, lows falling
    assert trend(path(EQUAL_BOTH), 1, 1).trends[-1] is Trend.RANGE


def test_trend_alignment_metadata():
    s = path(UP)
    t = trend(s, 1, 1)
    assert t.open_time_ms == s.open_time_ms and t.available_at_ms == s.available_at_ms
    assert t.source_fingerprint == s.fingerprint and t.timeframe == s.timeframe and len(t) == len(s)


def test_trend_uses_only_pivots_confirmed_by_then():
    # the 4th pivot high (idx 7, confirmed at 8) must not change the value at bar 7
    full = trend(path(UP), 1, 1).trends
    assert full[7] is Trend.UP and trend(path(UP[:7]), 1, 1).trends == full[:7]


# ---------- zones ----------

def test_zone_history_hand_checked():
    s = path(UP)  # ATR(1) = true range: 3.5 at the high confirmations, 4.5 at the low confirmations
    ev = zone_events(s, 1, 1, atr_period=1, tolerance_atr=0.5)
    got = [(e.zone_id, e.kind, e.level, e.touch_count, e.pivot_index) for e in ev]
    assert got == [
        (0, ZoneKind.RESISTANCE, 12.5, 1, 1), (1, ZoneKind.SUPPORT, 8.5, 1, 2),
        (0, ZoneKind.RESISTANCE, 12.5, 2, 3), (1, ZoneKind.SUPPORT, 8.5, 2, 4),
        (2, ZoneKind.RESISTANCE, 14.5, 1, 5), (1, ZoneKind.SUPPORT, 8.5, 3, 6),
        (2, ZoneKind.RESISTANCE, 14.5, 2, 7)]
    assert ev[0].tolerance == 0.5 * 3.5 and ev[1].tolerance == 0.5 * 4.5  # ATR at the confirmation bar
    assert (ev[2].first_confirmed_at_ms, ev[2].last_confirmed_at_ms) == (s.available_at_ms[2], s.available_at_ms[4])
    assert [e.available_at_ms for e in ev] == [s.available_at_ms[c] for c in (2, 3, 4, 5, 6, 7, 8)]
    assert all(e.pivot_open_ms == s.open_time_ms[e.pivot_index] for e in ev)


def test_zone_tolerance_scales_with_atr():
    tight = zone_events(path(UP), 1, 1, atr_period=1, tolerance_atr=0.2)
    assert [e.touch_count for e in tight] == [1] * len(tight)  # nothing is close enough to join
    wide = zone_events(path(UP), 1, 1, atr_period=1, tolerance_atr=100)
    assert {(e.kind, e.zone_id) for e in wide} == {(ZoneKind.RESISTANCE, 0), (ZoneKind.SUPPORT, 1)}
    assert [e.touch_count for e in wide if e.kind is ZoneKind.RESISTANCE] == [1, 2, 3, 4]  # 4 highs, one zone
    assert [e.touch_count for e in wide if e.kind is ZoneKind.SUPPORT] == [1, 2, 3]


def test_zone_warmup_pivot_without_atr_makes_no_event():
    ev = zone_events(path(UP), 1, 1, atr_period=3, tolerance_atr=0.5)  # ATR first exists at bar 3
    assert ev[0].kind is ZoneKind.SUPPORT and ev[0].pivot_index == 2  # the high at bar 1 (confirmed at 2) has no ATR


def test_zone_events_are_append_only_under_prefixes():
    s = random_series(2, 150)
    full = zone_events(s)
    assert len(full) > 5
    for k in range(20, 151, 3):
        prefix = rows([(float(h), float(lo), float(c)) for h, lo, c in zip(
            s.high[:k], s.low[:k], s.close[:k], strict=True)])
        assert zone_events(prefix) == tuple(e for e in full if e.available_at_ms <= prefix.available_at_ms[-1])


@pytest.mark.parametrize("bad", [0, -1.0, float("nan"), float("inf"), True, "1", None])
def test_bad_zone_tolerance(bad):
    with pytest.raises(InvalidParameter):
        zone_events(path(UP), 1, 1, tolerance_atr=bad)


# ---------- BOS / CHoCH ----------

def up_rows(extra: list[tuple[float, float, float]]) -> Series:
    return rows([(v + 0.5, v - 0.5, float(v)) for v in UP] + extra)


def test_bos_with_the_trend_and_known_levels_only():
    s = up_rows([(16.5, 15.0, 16.0)])  # closes above the newest swing high (15.5, pivot idx 7, confirmed at 8)
    ev = structure_events(s, 1, 1)
    assert [(e.kind, e.direction, e.index, e.level, e.level_pivot_index) for e in ev] == [
        (StructureEventKind.BOS, Direction.UP, 7, 14.5, 5), (StructureEventKind.BOS, Direction.UP, 9, 15.5, 7)]
    last = ev[-1]
    assert last.trend_before is Trend.UP and last.available_at_ms == s.available_at_ms[9]
    assert last.level_confirmed_at_ms == s.available_at_ms[8] < last.available_at_ms
    assert last.open_time_ms == s.open_time_ms[9]


def test_wick_beyond_a_level_is_not_a_break_and_equality_is_not_a_break():
    assert len(structure_events(up_rows([(17.0, 15.0, 15.4)]), 1, 1)) == 1  # wick to 17, close 15.4: earlier BOS only
    assert len(structure_events(up_rows([(16.0, 15.0, 15.5)]), 1, 1)) == 1  # close exactly on the level
    assert len(structure_events(up_rows([(16.0, 15.0, 15.6)]), 1, 1)) == 2  # one tick beyond is a break


def test_choch_against_the_trend():
    s = up_rows([(11.0, 9.5, 10.0)])  # closes below the newest swing low (10.5, idx 6, confirmed at 7)
    ev = structure_events(s, 1, 1)
    choch = ev[-1]
    assert (choch.kind, choch.direction, choch.index, choch.level, choch.level_pivot_index, choch.trend_before) == (
        StructureEventKind.CHOCH, Direction.DOWN, 9, 10.5, 6, Trend.UP)
    assert [e.kind for e in ev] == [StructureEventKind.BOS, StructureEventKind.CHOCH]


def test_down_trend_mirror():
    s = rows([(v + 0.5, v - 0.5, float(v)) for v in DOWN] + [(7.5, 6.0, 7.0)])  # new low below the swing low 7.5
    ev = structure_events(s, 1, 1)
    last = ev[-1]
    assert (last.kind, last.direction, last.trend_before) == (StructureEventKind.BOS, Direction.DOWN, Trend.DOWN)
    up = rows([(v + 0.5, v - 0.5, float(v)) for v in DOWN] + [(14.0, 11.0, 13.0)])  # close above the newest high 12.5
    assert structure_events(up, 1, 1)[-1].kind is StructureEventKind.CHOCH


def test_no_events_without_an_established_trend():
    assert structure_events(path(EXPANDING + [20]), 1, 1) == ()  # RANGE: nothing reported
    assert structure_events(path([1, 2, 3, 4, 5]), 1, 1) == ()


def test_a_level_fires_once():
    s = up_rows([(16.5, 15.0, 16.0), (17.5, 16.0, 17.0)])
    assert [e.level for e in structure_events(s, 1, 1)].count(15.5) == 1


def test_events_never_relabelled_by_later_bars():
    s = up_rows([(16.5, 15.0, 16.0), (17.5, 16.0, 17.0), (19.0, 17.0, 18.0)])
    full = structure_events(s, 1, 1)
    for k in range(1, len(s) + 1):
        prefix = rows([(float(h), float(lo), float(c)) for h, lo, c in zip(
            s.high[:k], s.low[:k], s.close[:k], strict=True)])
        assert structure_events(prefix, 1, 1) == tuple(e for e in full if e.index < k)


# ---------- look-ahead across everything ----------

def outputs(s: Series):
    return find_pivots(s), trend(s).trends, zone_events(s, atr_period=3), structure_events(s)


def test_future_poisoning():
    s = random_series(3, 100)
    base_pivots, base_trend, base_zones, base_events = outputs(s)
    for k in (30, 60, 90):
        poison = [(float(h), float(lo), float(c)) for h, lo, c in zip(s.high[:k], s.low[:k], s.close[:k], strict=True)]
        poison += [(900000.0, 5.0, 450000.0) if j % 2 else (60.0, 1.0, 30.0) for j in range(100 - k)]
        pv = outputs(rows(poison))
        assert tuple(p for p in pv[0] if p.confirmed_index < k) == tuple(
            p for p in base_pivots if p.confirmed_index < k)
        assert pv[1][:k] == base_trend[:k]
        limit = s.available_at_ms[k - 1]
        assert tuple(e for e in pv[2] if e.available_at_ms <= limit) == tuple(
            e for e in base_zones if e.available_at_ms <= limit)
        assert tuple(e for e in pv[3] if e.index < k) == tuple(e for e in base_events if e.index < k)


def test_determinism_and_trend_prefix_invariance():
    s = random_series(4, 300)
    assert outputs(s) == outputs(random_series(4, 300))
    full = trend(s).trends
    for k in range(1, 301, 7):
        part = rows([(float(h), float(lo), float(c)) for h, lo, c in zip(
            s.high[:k], s.low[:k], s.close[:k], strict=True)])
        assert trend(part).trends == full[:k]


# ---------- breakouts and failed breakouts ----------

K = BreakoutEventKind


def zone_base(closes: list[float]) -> Series:
    """One resistance zone: swing high 12 (idx 1), ATR(1) at its confirmation (bar 2) = 2, so tolerance 1.0 and
    boundary 13.0. Later highs sit at 50 (no new resistance near the price), lows follow the closes."""
    return rows([(11, 9, 10), (12, 10, 11), (11, 9, 10)] + [(50, c - 0.5, c) for c in closes])


def mirror(s: Series) -> Series:
    """Reflect every price about 100: resistance becomes support, up becomes down."""
    return rows([(100 - lo, 100 - h, 100 - c) for h, lo, c in zip(s.high, s.low, s.close, strict=True)])


def bo(closes: list[float], horizon: int = 5):
    return breakout_events(zone_base(closes), 1, 1, 1, 0.5, horizon)


def brief(events):
    return [(e.kind, e.index) for e in events]


def test_breakout_above_resistance_with_frozen_zone_fields():
    s = zone_base([12.5, 13.5, 13.6])
    (b,) = breakout_events(s, 1, 1, 1, 0.5)
    assert (b.kind, b.status, b.direction, b.zone_id, b.index, b.breakout_index) == (
        K.BREAKOUT, BreakoutStatus.PENDING, Direction.UP, 0, 4, 4)
    assert (b.level, b.tolerance, b.boundary, b.horizon) == (12.0, 1.0, 13.0, 5)
    assert b.open_time_ms == s.open_time_ms[4] and b.available_at_ms == s.available_at_ms[4]
    assert b.breakout_id == "z0:up:b4" and b.event_id == "z0:up:b4:breakout"
    # the frozen fields equal the zone event known before the breakout candle
    events = zone_events(s, 1, 1, 1, 0.5)
    known = [e for e in events if e.zone_id == b.zone_id and e.available_at_ms < b.available_at_ms]
    zone = known[-1]
    assert (zone.level, zone.tolerance, zone.level + zone.tolerance) == (b.level, b.tolerance, b.boundary)


def test_breakout_below_support_is_the_mirror():
    mirrored = breakout_events(mirror(zone_base([12.5, 13.5, 13.6, 13.7, 13.8, 13.9, 14.0])), 1, 1, 1, 0.5)
    original = bo([12.5, 13.5, 13.6, 13.7, 13.8, 13.9, 14.0])
    assert brief(mirrored) == brief(original) == [(K.BREAKOUT, 4), (K.CONFIRMED_CONTINUATION, 9)]
    assert mirrored[0].direction is Direction.DOWN and mirrored[0].level == 88.0 and mirrored[0].boundary == 87.0


def test_wick_and_equality_are_not_breakouts():
    assert bo([12.5, 13.0, 12.0]) == ()  # close exactly on the boundary
    wick = rows([(11, 9, 10), (12, 10, 11), (11, 9, 10), (50, 12, 12.5), (50, 12.5, 12.9)])  # high 50, closes inside
    assert breakout_events(wick, 1, 1, 1, 0.5) == ()
    assert brief(bo([12.5, 13.01])) == [(K.BREAKOUT, 4)]  # one tick beyond is a breakout


def test_pending_until_the_horizon_then_continuation():
    closes = [12.5, 13.5, 13.6, 13.7, 13.8, 13.9, 14.0]  # breakout at bar 4, horizon bars 5..9
    assert brief(bo(closes)) == [(K.BREAKOUT, 4), (K.CONFIRMED_CONTINUATION, 9)]
    assert brief(bo(closes[:-1])) == [(K.BREAKOUT, 4)]  # through bar 8: still pending, nothing terminal
    done = bo(closes)[1]
    assert (done.status, done.breakout_id, done.event_id) == (
        BreakoutStatus.CONFIRMED_CONTINUATION, "z0:up:b4", "z0:up:b4:confirmed_continuation")
    assert (done.level, done.tolerance, done.boundary) == (12.0, 1.0, 13.0)
    assert done.available_at_ms == zone_base(closes).available_at_ms[9]


def test_failure_at_first_and_last_horizon_bar():
    first = bo([12.5, 13.5, 12.9])
    assert brief(first) == [(K.BREAKOUT, 4), (K.FAILED, 5)] and first[1].status is BreakoutStatus.FAILED
    last = bo([12.5, 13.5, 13.6, 13.7, 13.8, 13.9, 12.9])
    assert brief(last) == [(K.BREAKOUT, 4), (K.FAILED, 9)]
    on_boundary = bo([12.5, 13.5, 13.6, 13.7, 13.8, 13.9, 13.0])  # equal to the boundary counts as back inside
    assert brief(on_boundary) == [(K.BREAKOUT, 4), (K.FAILED, 9)]


def test_exactly_one_terminal_event_and_no_repeat_while_pending():
    ev = bo([12.5, 13.5, 13.6, 13.7, 13.8, 13.9, 14.0, 14.5, 15.0])  # keeps going far beyond the boundary
    assert brief(ev) == [(K.BREAKOUT, 4), (K.CONFIRMED_CONTINUATION, 9)]  # one breakout, one outcome, no repeats
    assert len({e.event_id for e in ev}) == len(ev)


def test_rearm_after_failure_is_immediate_and_after_continuation_needs_a_close_inside():
    again = bo([12.5, 13.5, 12.9, 13.5, 13.6])
    assert brief(again) == [(K.BREAKOUT, 4), (K.FAILED, 5), (K.BREAKOUT, 6)]  # the failing close is the re-arming close
    assert again[2].breakout_id == "z0:up:b6"
    # after a confirmed continuation: bar 10 is still beyond (no new one), bar 11 closes inside, bar 12 breaks again
    ev = bo([12.5, 13.5, 13.6, 13.7, 13.8, 13.9, 14.0, 14.0, 12.0, 13.5])
    assert brief(ev) == [(K.BREAKOUT, 4), (K.CONFIRMED_CONTINUATION, 9), (K.BREAKOUT, 12)]


def test_zone_must_be_known_before_the_breakout_candle():
    # the closing candle that confirms the pivot is bar 2 itself; a close beyond 13 on bar 2 cannot break a zone that
    # only becomes knowable once bar 2 has closed
    early = rows([(11, 9, 10), (12, 10, 11), (14, 9, 13.5), (50, 12, 13.6)])
    assert all(e.index > 2 for e in breakout_events(early, 1, 1, 1, 0.5))


def test_breakout_horizon_parameter_and_validation():
    assert brief(bo([12.5, 13.5, 13.6, 13.7], horizon=2)) == [(K.BREAKOUT, 4), (K.CONFIRMED_CONTINUATION, 6)]
    for bad in (0, -1, 1.5, True, None):
        with pytest.raises(InvalidParameter):
            breakout_events(zone_base([12.5]), 1, 1, 1, 0.5, bad)


def breakout_series(seed: int) -> Series:
    return random_series(seed, 220)


def test_breakout_prefix_invariance_and_poisoning():
    s = breakout_series(5)
    full = breakout_events(s, atr_period=3)
    assert len(full) >= 4 and {e.kind for e in full} >= {K.BREAKOUT, K.FAILED}
    for k in range(5, 221, 5):
        part = rows([(float(h), float(lo), float(c)) for h, lo, c in zip(
            s.high[:k], s.low[:k], s.close[:k], strict=True)])
        assert breakout_events(part, atr_period=3) == tuple(e for e in full if e.index < k)
    for k in (60, 120, 180):
        poison = [(float(h), float(lo), float(c)) for h, lo, c in zip(s.high[:k], s.low[:k], s.close[:k], strict=True)]
        poison += [(900000.0, 5.0, 450000.0) if j % 2 else (60.0, 1.0, 30.0) for j in range(220 - k)]
        assert tuple(e for e in breakout_events(rows(poison), atr_period=3) if e.index < k) == tuple(
            e for e in full if e.index < k)
    assert breakout_events(s, atr_period=3) == full  # determinism


def test_outcomes_follow_their_breakout_and_use_its_frozen_fields():
    s = breakout_series(6)
    events = breakout_events(s, atr_period=3)
    origins = {e.breakout_id: e for e in events if e.kind is K.BREAKOUT}
    seen_terminal = set()
    for e in events:
        if e.kind is K.BREAKOUT:
            continue
        o = origins[e.breakout_id]
        assert o.index < e.index <= o.index + 5
        assert (e.level, e.tolerance, e.boundary) == (o.level, o.tolerance, o.boundary)
        assert e.breakout_id not in seen_terminal  # one terminal outcome per breakout
        seen_terminal.add(e.breakout_id)
        assert e.available_at_ms == s.available_at_ms[e.index]


# ---------- CHoCH episodes ----------

def test_choch_once_per_episode_and_bos_unaffected():
    # UP episode; bar 9 closes below the newest swing low (CHoCH down); bar 10 closes below it again while the
    # confirming pivot is still pending and the trend is still UP: no second CHoCH in the same episode
    s = up_rows([(11.0, 9.5, 10.0), (10.5, 9.0, 9.5)])
    ev = structure_events(s, 1, 1)
    assert [(e.kind, e.index) for e in ev] == [(StructureEventKind.BOS, 7), (StructureEventKind.CHOCH, 9)]
    assert trend(s, 1, 1).trends[9] is Trend.UP  # the episode really was still running at bar 10's evaluation


def test_choch_again_in_a_new_episode_and_bos_in_between():
    # up, CHoCH down, then a full rebuild of an up-trend (the trend leaves UP and re-enters it), then CHoCH down again
    leg = [10, 12, 9, 13, 10, 14, 11, 15, 12]  # the UP zigzag
    first = [(v + 0.5, v - 0.5, float(v)) for v in leg] + [(11.0, 9.5, 10.0)]
    fall = [(v + 0.5, v - 0.5, float(v)) for v in (9, 6, 8, 5, 7, 4, 6, 3, 5)]  # lower highs and lower lows: DOWN
    rise = [(v + 0.5, v - 0.5, float(v)) for v in (6, 8, 5, 9, 6, 10, 7, 11, 8, 12, 9, 13, 10, 14, 11)]  # UP again
    s = rows(first + fall + rise + [(14.0, 5.0, 6.0)])
    t = trend(s, 1, 1).trends
    ev = structure_events(s, 1, 1)
    chochs = [e for e in ev if e.kind is StructureEventKind.CHOCH]
    downs = [e for e in chochs if e.direction is Direction.DOWN]
    assert len(downs) >= 2
    first_i, last_i = downs[0].index, downs[-1].index
    assert any(v is not Trend.UP for v in t[first_i:last_i])  # the first episode ended before the second CHoCH
    assert all(e.trend_before is Trend.UP for e in downs)
    assert len({(e.index, e.kind) for e in ev}) == len(ev)


def test_choch_up_and_down_are_independent_directions():
    leg = [14, 11, 13, 10, 12, 9, 11, 8, 10]  # DOWN zigzag: newest high 11.5 (pivot idx 6)
    s = rows([(v + 0.5, v - 0.5, float(v)) for v in leg] + [(13.0, 11.0, 12.0)])  # closes above the newest high
    ev = structure_events(s, 1, 1)
    assert ev[-1].kind is StructureEventKind.CHOCH and ev[-1].direction is Direction.UP


# ---------- M3.10: HH / HL / LH / LL / EH / EL labels ----------

import dataclasses  # noqa: E402

from tradeplat.analytics.structure import LabelKind, structure_labels  # noqa: E402


def kinds(s: Series, left: int = 1, right: int = 1) -> list[str]:
    return [lb.label.value for lb in structure_labels(s, left, right)]


def test_high_labels_hh_lh_eh_and_first_pivot_is_baseline():
    # highs (v + .5) at indices 1, 3, 5, 7: 12.5, 13.5 (HH), 13.5 (EH), 12.5 (LH)
    s = path([10, 12, 9, 13, 9, 13, 9, 12, 9])
    labels = [lb for lb in structure_labels(s, 1, 1) if lb.pivot_kind is PivotKind.HIGH]
    assert [lb.label for lb in labels] == [LabelKind.HH, LabelKind.EH, LabelKind.LH]
    assert [(lb.index, lb.previous_index) for lb in labels] == [(3, 1), (5, 3), (7, 5)]
    assert [(lb.price, lb.previous_price) for lb in labels] == [(13.5, 12.5), (13.5, 13.5), (12.5, 13.5)]


def test_low_labels_hl_ll_el_alternating_with_highs():
    # lows (v - .5) at indices 2, 4, 6, 8: 8.5, 9.5 (HL), 9.5 (EL), 8.5 (LL)
    s = path([12, 9, 12, 10, 12, 10, 12, 9, 12, 12])
    low_labels = [lb.label for lb in structure_labels(s, 1, 1) if lb.pivot_kind is PivotKind.LOW]
    assert low_labels == [LabelKind.HL, LabelKind.EL, LabelKind.LL]
    assert kinds(s) == ["hl", "eh", "el", "eh", "ll", "eh"]  # confirmation order; first high is a baseline


def test_labels_compare_same_kind_only_and_baselines_have_none():
    assert structure_labels(path([10, 12, 9]), 1, 1) == ()  # one high, one low: both baselines
    assert structure_labels(path([1, 2, 3, 4]), 1, 1) == ()


def test_label_exists_only_after_its_pivot_is_confirmed():
    s = path(UP)
    full = structure_labels(s, 1, 1)
    assert len(full) > 0
    for lb in full:
        assert lb.confirmed_at_ms == s.available_at_ms[lb.index + 1]  # pivot at i is knowable when bar i + right closed
        shorter = path(UP[:lb.index + 1])  # the confirming bar has not arrived
        assert lb.index not in [x.index for x in structure_labels(shorter, 1, 1)]
    assert [x.confirmed_at_ms for x in full] == sorted(x.confirmed_at_ms for x in full)


def test_label_metadata_immutability_and_determinism():
    s = path(UP)
    a = structure_labels(s, 1, 1)
    assert a == structure_labels(s, 1, 1)
    assert all(x.source_fingerprint == s.fingerprint for x in a)
    assert all(x.pivot_open_ms == s.open_time_ms[x.index] for x in a)
    with pytest.raises(dataclasses.FrozenInstanceError):
        a[0].label = LabelKind.LL  # type: ignore[misc]
    assert isinstance(a, tuple)


@pytest.mark.parametrize("bad", [0, -1, 1.5, True, None])
def test_label_bad_windows(bad):
    with pytest.raises(InvalidParameter):
        structure_labels(path(UP), bad, 1)
    with pytest.raises(InvalidParameter):
        structure_labels(path(UP), 1, bad)


def _strip_fp(labels):
    return [dataclasses.replace(x, source_fingerprint="") for x in labels]


def test_label_prefix_invariance_and_future_poisoning():
    full_series = random_series(5, 150)
    full = _strip_fp(structure_labels(full_series))
    assert len(full) > 15
    for k in range(1, 151):
        prefix = rows([(float(h), float(lo), float(c)) for h, lo, c in zip(
            full_series.high[:k], full_series.low[:k], full_series.close[:k], strict=True)])
        assert _strip_fp(structure_labels(prefix)) == [x for x in full if x.index + 2 < k]
    cut = 70
    poisoned = rows([(float(h), float(lo), float(c)) for h, lo, c in zip(
        full_series.high[:cut], full_series.low[:cut], full_series.close[:cut], strict=True)]
        + [(900000.0, 5.0, 450000.0) if j % 2 else (60.0, 1.0, 30.0) for j in range(150 - cut)])
    got = [x for x in _strip_fp(structure_labels(poisoned)) if x.index + 2 < cut]
    assert got == [x for x in full if x.index + 2 < cut]


def test_labels_agree_with_trend_on_random_data():
    for seed in (1, 2, 3, 4):
        s = random_series(seed, 200)
        labels = structure_labels(s)
        trends = trend(s).trends
        seen_up = seen_down = 0
        for t in range(len(s)):
            known = [lb for lb in labels if s.available_at_ms.index(lb.confirmed_at_ms) <= t]
            h = [lb.label for lb in known if lb.pivot_kind is PivotKind.HIGH]
            lo = [lb.label for lb in known if lb.pivot_kind is PivotKind.LOW]
            if not h or not lo:
                continue  # fewer than two pivots of a kind: the trend must be UNDEFINED
            if h[-1] is LabelKind.HH and lo[-1] is LabelKind.HL:
                assert trends[t] is Trend.UP
                seen_up += 1
            elif h[-1] is LabelKind.LH and lo[-1] is LabelKind.LL:
                assert trends[t] is Trend.DOWN
                seen_down += 1
            else:
                assert trends[t] is Trend.RANGE  # any equal or mixed pair is neither up nor down
        assert seen_up + seen_down > 0
    assert trend(path(UP), 1, 1).trends[-1] is Trend.UP and kinds(path(UP))[-2:] == ["hl", "hh"]
