"""M3.6: multi-timeframe alignment. Expected rows come from hand-worked boundary cases and from a brute-force reference
that scans the higher candles directly instead of using the production grid arithmetic."""
import random

import pytest

from tests.test_analytics_foundation import candle
from tradeplat.analytics.errors import InvalidParameter, InvalidSeries
from tradeplat.analytics.indicators.moving_average import sma
from tradeplat.analytics.mtf import AlignReason, align
from tradeplat.analytics.series import Series, build_series
from tradeplat.core.timeframes import Timeframe
from tradeplat.market_data.models import Exchange

M5, H1, D1, W1 = Timeframe.M5, Timeframe.H1, Timeframe.D1, Timeframe.W1
BASE = 1_699_999_200_000  # 2023-11-14 22:00 UTC, hour aligned
HOUR0 = H1.floor(BASE)
DAY0 = D1.floor(BASE)
WEEK0 = W1.floor(BASE)
FAR = 4_000_000_000_000  # as_of far after every fixture candle


def make(tf: Timeframe, start: int, closes: list[float], settle: int = 2000, symbol: str = "BTCUSDT",
         exchange: Exchange = Exchange.BINANCE) -> Series:
    cs = [candle(i, str(c), tf=tf, symbol=symbol, exchange=exchange, open_time_ms=start + i * tf.duration_ms)
          for i, c in enumerate(closes)]
    return build_series(cs, FAR, settle)


def ramp(n: int, step: float = 10.0) -> list[float]:
    return [step * (i + 1) for i in range(n)]


def reference(lower: Series, higher: Series, values: tuple[float | None, ...]):
    """Brute force: of all higher candles knowable at the lower row's availability pick the one on the newest grid slot,
    and demand it is exactly the slot that closed last (otherwise it is missing, never an older one)."""
    out = []
    dur = higher.timeframe.duration_ms
    for avail in lower.available_at_ms:
        slot = avail - dur - lower.settle_ms
        newest_slot = higher.timeframe.anchor_ms + ((slot - higher.timeframe.anchor_ms) // dur) * dur
        if newest_slot < 0:
            out.append((None, AlignReason.NOT_YET_AVAILABLE, None))
            continue
        visible = [k for k, t in enumerate(higher.open_time_ms) if higher.available_at_ms[k] <= avail]
        if visible and higher.open_time_ms[visible[-1]] == newest_slot:
            k = visible[-1]
            v = values[k]
            out.append((newest_slot, AlignReason.OK if v is not None else AlignReason.WARMUP, v))
        else:
            out.append((None, AlignReason.MISSING_HTF, None))
    return out


def check_against_reference(lower: Series, higher: Series, period: int = 3):
    ind = sma(higher, period)
    got = align(lower, higher, ind)
    want = reference(lower, higher, ind.values)
    assert [(r.htf_open_ms, r.reason, r.value) for r in got.rows] == want
    return got


# ---------- hand-worked boundaries ----------

def test_1h_on_5m_availability_boundary_including_equality():
    higher = make(H1, HOUR0 - 6 * H1.duration_ms, ramp(12))  # hours HOUR0-6h .. HOUR0+5h
    lower = make(M5, HOUR0, [1.0] * 24)  # two hours of 5-minute candles
    ind = sma(higher, 2)
    rows = align(lower, higher, ind).rows
    hour = H1.duration_ms
    # the 10:55-style candle (index 11) closes at HOUR0 + 1h + 2s, exactly when the HOUR0 hour is knowable: usable
    assert rows[11].available_at_ms == HOUR0 + hour + 2000
    assert rows[11].htf_open_ms == HOUR0 and rows[11].htf_available_at_ms == HOUR0 + hour + 2000
    assert rows[11].value == ind.values[6] and rows[11].reason is AlignReason.OK
    # one candle earlier (index 10) is one 5-minute step short: the HOUR0 hour is not yet knowable, the previous one is
    assert rows[10].htf_open_ms == HOUR0 - hour and rows[10].value == ind.values[5]
    assert rows[0].htf_open_ms == HOUR0 - hour  # the first candle of the hour still sees only the hour before
    assert rows[23].htf_open_ms == HOUR0 + hour
    assert all(r.htf_available_at_ms <= r.available_at_ms for r in rows)


def test_1d_on_1h_midnight_boundary():
    higher = make(D1, DAY0 - 2 * D1.duration_ms, ramp(6))
    lower = make(H1, DAY0, [1.0] * 72)
    rows = align(lower, higher, sma(higher, 2)).rows
    day = D1.duration_ms
    assert rows[22].htf_open_ms == DAY0 - day  # 22:00 candle closes 23:00:02: today's daily candle is still forming
    assert rows[23].htf_open_ms == DAY0  # 23:00 candle closes 00:00:02: the daily candle closing then is visible
    assert rows[24].htf_open_ms == DAY0 and rows[47].htf_open_ms == DAY0 + day


def test_1w_on_1d_monday_boundary():
    higher = make(W1, WEEK0 - 2 * W1.duration_ms, ramp(6))
    lower = make(D1, WEEK0, [1.0] * 21)  # three weeks of daily candles starting on a Monday
    rows = align(lower, higher, sma(higher, 2)).rows
    week = W1.duration_ms
    assert W1.floor(WEEK0) == WEEK0 and W1.is_aligned(WEEK0)
    assert rows[5].htf_open_ms == WEEK0 - week  # Saturday candle
    assert rows[6].htf_open_ms == WEEK0  # Sunday candle closes Monday 00:00:02, the weekly candle's availability
    assert rows[6].available_at_ms == rows[6].htf_available_at_ms
    assert rows[13].htf_open_ms == WEEK0 + week


def test_reference_agrees_for_all_three_pairs():
    check_against_reference(make(M5, HOUR0, [1.0] * 60), make(H1, HOUR0 - 4 * H1.duration_ms, ramp(10)))
    check_against_reference(make(H1, DAY0, [1.0] * 96), make(D1, DAY0 - 2 * D1.duration_ms, ramp(8)))
    check_against_reference(make(D1, WEEK0, [1.0] * 28), make(W1, WEEK0 - 2 * W1.duration_ms, ramp(6)))


@pytest.mark.parametrize("settle", [0, 2000, 60_000])
def test_settle_margin_is_respected_on_both_sides(settle):
    higher = make(H1, HOUR0 - 4 * H1.duration_ms, ramp(10), settle)
    lower = make(M5, HOUR0, [1.0] * 36, settle)
    got = check_against_reference(lower, higher)
    assert got.rows[11].htf_open_ms == HOUR0  # equality of availability instants works for any margin
    assert got.rows[10].htf_open_ms == HOUR0 - H1.duration_ms
    assert got.rows[11].available_at_ms == HOUR0 + H1.duration_ms + settle


def test_settle_longer_than_a_lower_candle_delays_the_higher_candle():
    settle = 150_000  # 2.5 minutes: longer than a 1-minute lower candle
    higher = make(H1, HOUR0 - 4 * H1.duration_ms, ramp(10), settle)
    lower = make(Timeframe.M1, HOUR0, [1.0] * 130, settle)
    got = check_against_reference(lower, higher)
    boundary = HOUR0 + H1.duration_ms + settle  # when the HOUR0 candle becomes knowable
    for r in got.rows:
        assert (r.htf_open_ms == HOUR0) == (boundary <= r.available_at_ms < boundary + H1.duration_ms)


# ---------- explicit reasons ----------

def test_warmup_missing_start_missing_end_and_not_yet_available():
    higher = make(H1, HOUR0, ramp(5))  # hours HOUR0 .. HOUR0+4h; sma(3) is warm from the third candle
    lower = make(M5, HOUR0 - 2 * H1.duration_ms, [1.0] * 96)  # starts two hours before the higher series
    got = align(lower, higher, sma(higher, 3))
    reasons = [(r.htf_open_ms, r.reason) for r in got.rows]
    assert reasons[0] == (None, AlignReason.MISSING_HTF)  # before the higher series starts: never an older value
    first_warm = next(r for r in got.rows if r.reason is AlignReason.WARMUP)
    assert first_warm.value is None and first_warm.htf_open_ms == HOUR0  # candle present, indicator warming up
    assert any(r.reason is AlignReason.OK for r in got.rows)
    last = got.rows[-1]
    assert last.reason is AlignReason.MISSING_HTF and last.value is None and last.htf_open_ms is None  # series ended
    check_against_reference(lower, higher)


def test_no_older_value_is_substituted_across_a_missing_slot():
    higher = make(H1, HOUR0, ramp(3))
    lower = make(M5, HOUR0 + 6 * H1.duration_ms, [1.0] * 12)  # 6 hours after the higher series ended
    assert {r.reason for r in align(lower, higher, sma(higher, 1)).rows} == {AlignReason.MISSING_HTF}


def test_not_yet_available_near_the_epoch():
    lower = make(M5, 0, [1.0] * 14)
    higher = make(H1, 5 * H1.duration_ms, ramp(3))
    rows = align(lower, higher, sma(higher, 1)).rows
    assert rows[0].reason is AlignReason.NOT_YET_AVAILABLE and rows[0].htf_open_ms is None  # no hour can have closed
    assert rows[11].reason is AlignReason.MISSING_HTF  # the hour 0 candle should exist by now, but is not supplied
    assert all(r.value is None for r in rows)


# ---------- input validation ----------

def test_rejections():
    h = make(H1, HOUR0, ramp(5))
    ind = sma(h, 2)
    same = make(H1, HOUR0, ramp(5))
    with pytest.raises(InvalidParameter):
        align(same, h, ind)  # same timeframe
    with pytest.raises(InvalidParameter):
        align(h, make(M5, HOUR0, ramp(5)), sma(make(M5, HOUR0, ramp(5)), 2))  # the "higher" one is shorter
    low = make(M5, HOUR0, ramp(5))
    with pytest.raises(InvalidSeries, match="exchange and symbol"):
        align(make(M5, HOUR0, ramp(5), symbol="ETHUSDT"), h, ind)
    with pytest.raises(InvalidSeries, match="exchange and symbol"):
        align(make(M5, HOUR0, ramp(5), exchange=Exchange.BYBIT), h, ind)
    with pytest.raises(InvalidSeries, match="settle"):
        align(make(M5, HOUR0, ramp(5), settle=0), h, ind)
    with pytest.raises(InvalidSeries, match="not computed"):
        align(low, h, sma(make(H1, HOUR0, ramp(6)), 2))  # indicator from a different higher series


def test_row_metadata_and_immutability():
    higher = make(H1, HOUR0 - 3 * H1.duration_ms, ramp(8))
    lower = make(M5, HOUR0, [1.0] * 24)
    got = align(lower, higher, sma(higher, 2))
    assert got.timeframe == M5 and got.source_timeframe == H1 and len(got) == 24 and got.name == "sma"
    assert got.lower_fingerprint == lower.fingerprint and got.source_fingerprint == higher.fingerprint
    assert tuple(r.open_time_ms for r in got.rows) == lower.open_time_ms
    assert tuple(r.available_at_ms for r in got.rows) == lower.available_at_ms
    assert all(r.source_timeframe == H1 for r in got.rows)
    with pytest.raises(AttributeError):
        got.rows[0].value = 1.0  # type: ignore[misc]


# ---------- look-ahead ----------

def scenario(seed: int = 1, hours: int = 30):
    r = random.Random(seed)  # noqa: S311
    hc = [round(r.uniform(50, 150), 3) for _ in range(hours)]
    lc = [round(r.uniform(50, 150), 3) for _ in range(hours * 12 - 24)]
    return hc, lc


def test_prefix_invariance_of_lower_series():
    hc, lc = scenario()
    higher = make(H1, HOUR0 - 4 * H1.duration_ms, hc)
    ind = sma(higher, 3)
    lower = make(M5, HOUR0, lc)
    full = align(lower, higher, ind).rows
    for k in range(1, len(lc) + 1, 7):
        assert align(make(M5, HOUR0, lc[:k]), higher, ind).rows == full[:k]


def test_appending_future_higher_candles_cannot_change_earlier_rows():
    hc, lc = scenario(2)
    start = HOUR0 - 4 * H1.duration_ms
    lower = make(M5, HOUR0, lc)
    full_h = make(H1, start, hc)
    full = align(lower, full_h, sma(full_h, 3)).rows
    for m in range(1, len(hc) + 1, 3):
        part = make(H1, start, hc[:m])
        rows = align(lower, part, sma(part, 3)).rows
        for a, b in zip(rows, full, strict=True):
            # a row either matches the full-history answer or reports that the (then future) candle is missing
            assert a == b or (a.reason is AlignReason.MISSING_HTF and a.value is None and a.htf_open_ms is None)
            if a.reason is not AlignReason.MISSING_HTF:
                assert a == b


def test_future_poisoning_on_both_sides():
    hc, lc = scenario(3)
    start = HOUR0 - 4 * H1.duration_ms
    higher = make(H1, start, hc)
    lower = make(M5, HOUR0, lc)
    base = align(lower, higher, sma(higher, 3)).rows
    cut = 15  # poison every higher candle from index 15 on
    bad_h = make(H1, start, hc[:cut] + [9e9 if i % 2 else 0.5 for i in range(len(hc) - cut)])
    poisoned = align(lower, bad_h, sma(bad_h, 3)).rows
    limit = bad_h.available_at_ms[cut]
    for a, b in zip(poisoned, base, strict=True):
        if a.available_at_ms < limit:
            assert a == b
    # poison the lower series' future: earlier rows are untouched
    k = 80
    bad_l = make(M5, HOUR0, lc[:k] + [9e9] * (len(lc) - k))
    assert align(bad_l, higher, sma(higher, 3)).rows[:k] == base[:k]


def test_determinism():
    hc, lc = scenario(4)
    higher = make(H1, HOUR0 - 4 * H1.duration_ms, hc)
    lower = make(M5, HOUR0, lc)
    a = align(lower, higher, sma(higher, 3))
    assert a == align(lower, higher, sma(higher, 3))
    assert a == align(make(M5, HOUR0, lc), make(H1, HOUR0 - 4 * H1.duration_ms, hc), sma(higher, 3))


def test_corrected_higher_candle_changes_fingerprint_and_only_later_values():
    hc, lc = scenario(5)
    start = HOUR0 - 4 * H1.duration_ms
    lower = make(M5, HOUR0, lc)
    old = make(H1, start, hc)
    fixed_closes = list(hc)
    fixed_closes[12] += 1.0  # a corrected candle (D-015)
    new = make(H1, start, fixed_closes)
    a, b = align(lower, old, sma(old, 3)), align(lower, new, sma(new, 3))
    assert a.source_fingerprint != b.source_fingerprint and a.lower_fingerprint == b.lower_fingerprint
    cut = new.available_at_ms[12]
    for x, y in zip(a.rows, b.rows, strict=True):
        if x.available_at_ms < cut:
            assert x == y  # nothing known before the corrected candle closed is affected
    assert any(x.value != y.value for x, y in zip(a.rows, b.rows, strict=True))


# ---------- M4.2: trend, regime and event alignment ----------

import dataclasses  # noqa: E402

from tradeplat.analytics.mtf import align_regime, align_trend, event_time, events_known_at  # noqa: E402
from tradeplat.analytics.structure import Trend, find_pivots, structure_events, trend, zone_events  # noqa: E402
from tradeplat.analytics.volatility import Regime, volatility_regime  # noqa: E402


def rand_closes(seed: int, n: int) -> list[float]:
    r = random.Random(seed)  # noqa: S311
    v, out = 100.0, []
    for _ in range(n):
        v = max(10.0, v + r.uniform(-4, 4))
        out.append(round(v, 3))
    return out


@pytest.mark.parametrize("pair", [(M5, H1, HOUR0), (H1, D1, DAY0), (D1, W1, WEEK0)])
def test_trend_and_regime_follow_the_same_reference_as_indicators(pair):
    low_tf, high_tf, start = pair
    per = high_tf.duration_ms // low_tf.duration_ms
    lower = make(low_tf, start, rand_closes(1, per * 9))
    higher = make(high_tf, start, rand_closes(2, 9))
    tr, rg = trend(higher, 1, 1), volatility_regime(higher, 2, 3)
    for aligned, states, undefined in ((align_trend(lower, higher, tr), tr.trends, Trend.UNDEFINED),
                                       (align_regime(lower, higher, rg), rg.regimes, Regime.UNDEFINED)):
        want = reference(lower, higher, tuple(0.0 if s != undefined else None for s in states))
        assert len(aligned) == len(lower)
        for row, (slot, reason, _) in zip(aligned.rows, want, strict=True):
            assert row.htf_open_ms == slot and row.reason is reason
            if reason is AlignReason.OK:
                assert row.value == states[higher.open_time_ms.index(slot)]
                assert row.htf_available_at_ms is not None and row.htf_available_at_ms <= row.available_at_ms
            else:
                assert row.value is None
    assert any(r.reason is AlignReason.WARMUP for r in align_trend(lower, higher, tr).rows)  # UNDEFINED is WARMUP


def test_state_alignment_never_substitutes_an_older_state_and_validates_inputs():
    lower = make(M5, HOUR0, rand_closes(3, 12 * 6))
    late = make(H1, HOUR0 + 7 * H1.duration_ms, rand_closes(4, 5))
    rows = align_trend(lower, late, trend(late, 1, 1)).rows
    assert all(r.reason is AlignReason.MISSING_HTF and r.value is None and r.htf_open_ms is None for r in rows)
    higher = make(H1, HOUR0, rand_closes(5, 8))
    other = make(H1, HOUR0, rand_closes(6, 8))
    with pytest.raises(InvalidSeries, match="not computed"):
        align_trend(lower, higher, trend(other, 1, 1))
    with pytest.raises(InvalidSeries, match="not computed"):
        align_regime(lower, higher, volatility_regime(other, 2, 3))
    with pytest.raises(InvalidSeries, match="exchange and symbol"):
        align_trend(make(M5, HOUR0, rand_closes(3, 20), symbol="ETHUSDT"), higher, trend(higher, 1, 1))
    with pytest.raises(InvalidSeries, match="settle"):
        align_trend(make(M5, HOUR0, rand_closes(3, 20), settle=0), higher, trend(higher, 1, 1))
    with pytest.raises(InvalidParameter):
        align_regime(higher, lower, volatility_regime(lower, 2, 3))
    with pytest.raises(AttributeError):
        align_trend(lower, higher, trend(higher, 1, 1)).rows[0].value = None  # type: ignore[misc]


def test_state_alignment_future_poisoning_and_prefix_invariance():
    lower = make(M5, HOUR0, rand_closes(7, 12 * 7))
    hc = rand_closes(8, 10)
    full = make(H1, HOUR0, hc)
    base = align_trend(lower, full, trend(full, 1, 1)).rows
    poisoned = make(H1, HOUR0, hc[:6] + [1e9 if i % 2 else 0.5 for i in range(4)])
    got = align_trend(lower, poisoned, trend(poisoned, 1, 1)).rows
    cutoff = HOUR0 + 6 * 3_600_000
    last_visible = max(i for i, r in enumerate(base) if r.htf_open_ms is not None and r.htf_open_ms < cutoff)
    assert base[:last_visible + 1] == got[:last_visible + 1]
    for k in (20, 40, 60, 84):
        part = align_regime(make(M5, HOUR0, rand_closes(7, 12 * 7)[:k]), full, volatility_regime(full, 2, 3)).rows
        whole = align_regime(lower, full, volatility_regime(full, 2, 3)).rows
        assert part == whole[:k]


def test_events_known_at_boundaries_order_and_validation():
    s = make(H1, HOUR0, rand_closes(9, 80))
    pivots = find_pivots(s, 1, 1)
    assert len(pivots) > 10
    times = [event_time(p) for p in pivots]
    assert times == sorted(times)
    mid = times[len(times) // 2]
    got = events_known_at(pivots, mid)
    assert got == tuple(p for p in pivots if p.confirmed_at_ms <= mid) and any(p.confirmed_at_ms == mid for p in got)
    assert events_known_at(pivots, mid - 1) == tuple(p for p in pivots if p.confirmed_at_ms < mid)  # equality only
    assert events_known_at(pivots, times[0] - 1) == () and events_known_at(pivots, FAR) == pivots
    assert events_known_at((), 5) == ()
    for events in (tuple(reversed(pivots)), pivots + pivots[:1]):
        with pytest.raises(InvalidSeries):
            events_known_at(events, FAR)
    for bad in (-1, True, 1.5, None):
        with pytest.raises(InvalidParameter):
            events_known_at(pivots, bad)  # type: ignore[arg-type]
    with pytest.raises(InvalidSeries, match="no availability"):
        events_known_at((object(),), 1)


def test_every_event_type_exposes_its_own_availability_time_and_is_never_early():
    s = make(H1, HOUR0, rand_closes(10, 150))
    streams = {"zones": zone_events(s, 1, 1, 3), "structure": structure_events(s, 1, 1), "pivots": find_pivots(s, 1, 1)}
    for name, events in streams.items():
        assert len(events) > 0, name
        for e in events:
            assert event_time(e) == getattr(e, "available_at_ms", getattr(e, "confirmed_at_ms", None))
    for k in (30, 70, 110, 150):
        cut = events_known_at(streams["pivots"], s.available_at_ms[k - 1])
        assert all(p.confirmed_index <= k - 1 for p in cut)  # nothing is exposed before its confirming bar
    frozen = dataclasses.is_dataclass(streams["pivots"][0]) and streams["pivots"][0].__dataclass_params__.frozen
    assert frozen
