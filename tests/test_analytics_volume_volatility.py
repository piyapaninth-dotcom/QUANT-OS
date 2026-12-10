"""M3.4: volume and volatility analytics. References: hand-checked numbers, exact Fractions, and
statistics.stdev / statistics.median, which are separate implementations from the code under test."""
import dataclasses
import math
import random
import statistics
from fractions import Fraction

import pytest

from tests.test_analytics_foundation import NOW, candle
from tests.test_analytics_indicators import ref_atr
from tradeplat.analytics.errors import InvalidParameter, InvalidSeries
from tradeplat.analytics.series import Series, build_series
from tradeplat.analytics.volatility import (
    Regime,
    atr_percent,
    historical_volatility,
    volatility_regime,
)
from tradeplat.analytics.volume import relative_volume, volume_sma
from tradeplat.core.timeframes import Timeframe


def with_volume(vols: list[str]) -> Series:
    return build_series([candle(i, "10", volume=v) for i, v in enumerate(vols)], NOW)


def closes_series(vals: list[str], tf: Timeframe = Timeframe.H1) -> Series:
    return build_series([candle(i, v, tf=tf) for i, v in enumerate(vals)], NOW)


def rows_series(rows: list[tuple[str, str, str]]) -> Series:
    return build_series([candle(i, c, high=h, low=lo) for i, (h, lo, c) in enumerate(rows)], NOW)


def close_to(got, want, tol=1e-9):
    assert len(got) == len(want)
    for g, w in zip(got, want, strict=True):
        if w is None:
            assert g is None
        else:
            assert g is not None and math.isfinite(g) and abs(g - float(w)) <= tol * max(1.0, abs(float(w)))


def rnd(seed: int, n: int, lo: float = 50, hi: float = 150) -> list[str]:
    r = random.Random(seed)  # noqa: S311
    return [f"{r.uniform(lo, hi):.4f}" for _ in range(n)]


# ---------- volume ----------

def test_volume_sma_known_and_reference():
    assert volume_sma(with_volume(["1", "2", "3", "4", "5"]), 3).values == (None, None, 2.0, 3.0, 4.0)
    vols = rnd(1, 120, 0, 1000)
    got = volume_sma(with_volume(vols), 20).values
    want = [None if i < 19 else sum((Fraction(v) for v in vols[i - 19:i + 1]), Fraction(0)) / 20 for i in range(120)]
    close_to(got, want)


def test_relative_volume_spike_excluded_from_its_own_baseline():
    # n=3, volumes 1 1 1 10 1: idx3 = 10 / mean(1,1,1) = 10 (a baseline with the spike would give 4);
    # idx4 = 1 / mean(1,1,10)
    out = relative_volume(with_volume(["1", "1", "1", "10", "1"]), 3).values
    assert out[:3] == (None,) * 3 and out[3] == 10.0 and abs(out[4] - 3.0 / 12.0) < 1e-12


def test_relative_volume_without_spike_is_one():
    assert relative_volume(with_volume(["5"] * 8), 4).values[4:] == (1.0,) * 4


def test_relative_volume_zero_baseline_is_none_not_infinity():
    out = relative_volume(with_volume(["0", "0", "0", "5", "0", "0", "0", "0"]), 3).values
    assert out[3] is None  # baseline 0 with a current volume of 5 would be infinity
    assert out[4] == 0.0 and out[5] == 0.0  # the spike is inside the baseline now: (0,0,5)/3 and (0,5,0)/3
    assert out[6] is None or out[6] == 0.0
    assert out[7] is None  # baseline (0,0,0) again: undefined, and zero volume itself is a valid input
    assert all(v is None or math.isfinite(v) for v in out)


def test_relative_volume_matches_reference():
    vols = rnd(2, 100, 1, 500)
    got = relative_volume(with_volume(vols), 20).values
    want = [None if i < 20 else Fraction(vols[i]) / (sum((Fraction(v) for v in vols[i - 20:i]), Fraction(0)) / 20)
            for i in range(100)]
    close_to(got, want)


# ---------- ATR percent ----------

ROWS = [("11", "9", "10"), ("12", "10", "11"), ("15", "13", "14"), ("14", "12", "13")]


def test_atr_percent_hand_checked():
    # ATR(2) is 3.0 at index 2 (close 14) and 2.5 at index 3 (close 13)
    close_to(atr_percent(rows_series(ROWS), 2).values, [None, None, 100 * 3 / 14, 100 * 2.5 / 13])


def test_atr_percent_matches_exact_reference():
    r = random.Random(3)  # noqa: S311
    rows = []
    for _ in range(150):
        c = r.uniform(50, 150)
        rows.append((f"{c + r.uniform(0, 5):.4f}", f"{c - r.uniform(0, 5):.4f}", f"{c:.4f}"))
    ref = ref_atr(rows, 14)
    want = [None if a is None else 100 * a / Fraction(rows[i][2]) for i, a in enumerate(ref)]
    close_to(atr_percent(rows_series(rows)).values, want)


def test_non_positive_close_is_refused_everywhere():
    good = closes_series(["1", "2", "3", "4"])
    bad = dataclasses.replace(good, close=(1.0, 0.0, 3.0, 4.0))  # the boundary already rejects this; guard anyway
    for fn in (lambda s: atr_percent(s, 2), lambda s: historical_volatility(s, 2),
               lambda s: volatility_regime(s, 1, 1)):
        with pytest.raises(InvalidSeries):
            fn(bad)
    with pytest.raises(InvalidSeries, match="NON_POSITIVE_PRICE"):
        build_series([candle(0, "0")], NOW)


# ---------- historical volatility ----------

def ref_hv(vals: list[str], n: int, annual: float = 1.0) -> list[float | None]:
    logs = [math.log(float(vals[i]) / float(vals[i - 1])) for i in range(1, len(vals))]
    return [None if i < n else statistics.stdev(logs[i - n:i]) * annual for i in range(len(vals))]


def test_historical_volatility_matches_statistics_stdev():
    vals = rnd(4, 120, 10, 20)
    for n in (2, 5, 20):
        close_to(historical_volatility(closes_series(vals), n).values, ref_hv(vals, n))


def test_historical_volatility_hand_checked():
    # constant growth x2: every log return is ln 2, so the deviation is 0
    assert historical_volatility(closes_series(["1", "2", "4", "8"]), 2).values == (None, None, 0.0, 0.0)
    # closes 1, 2, 1: returns +ln2, -ln2: mean 0, sample variance (2 ln2^2) / (2-1)
    out = historical_volatility(closes_series(["1", "2", "1"]), 2).values
    assert abs(out[2] - math.sqrt(2) * math.log(2)) < 1e-12


def test_annualization_uses_365_day_calendar():
    vals = rnd(5, 40, 10, 20)
    plain = historical_volatility(closes_series(vals), 10).values
    for tf in (Timeframe.H1, Timeframe.M5, Timeframe.M15):
        s = closes_series(vals, tf)
        annual = historical_volatility(s, 10, annualize=True).values
        factor = math.sqrt(365 * 24 * 3_600_000 / tf.duration_ms)
        close_to(annual, [None if p is None else p * factor for p in plain], 1e-12)
    assert math.sqrt(365 * 24) == pytest.approx(93.59, abs=0.01)  # hourly: sqrt(8760)


def test_constant_price_has_zero_volatility():
    out = historical_volatility(closes_series(["7"] * 10), 4).values
    assert out[:4] == (None,) * 4 and out[4:] == (0.0,) * 6


def test_historical_volatility_numerically_stable_with_large_offset():
    vals = [f"{1_000_000_000 + i % 5}" for i in range(50)]
    close_to(historical_volatility(closes_series(vals), 10).values, ref_hv(vals, 10), 1e-9)


# ---------- regime ----------

def tr_series(a_values: list[str]) -> Series:
    """Close fixed at 100 so that ATR%(1) at each index after 0 equals the chosen range a (TR = a)."""
    rows = [("100", "100", "100")] + [(f"{100 + float(a)}", "100", "100") for a in a_values]
    return rows_series(rows)


def test_regime_hand_checked_with_median_baseline():
    # ATR%(period 1) per index 1..8: 2 2 2 1 4 3 1.5 3 ; baseline = median of the previous 3 values
    s = tr_series(["2", "2", "2", "1", "4", "3", "1.5", "3"])
    out = volatility_regime(s, atr_period=1, baseline_period=3)
    assert out.regimes[:4] == (Regime.UNDEFINED,) * 4  # first regime at atr_period + baseline_period = 4
    assert out.regimes[4:] == (Regime.CONTRACTION, Regime.EXPANSION, Regime.NORMAL, Regime.CONTRACTION, Regime.NORMAL)
    close_to(out.ratios, [None] * 4 + [0.5, 2.0, 1.5, 0.5, 1.0])  # idx6: ratio 1.5 is exactly upper, still NORMAL


def test_regime_lower_threshold_is_inclusive_normal():
    out = volatility_regime(tr_series(["4", "4", "4", "3"]), 1, 3)
    assert out.ratios[4] == 0.75 and out.regimes[4] is Regime.NORMAL


def test_regime_zero_baseline_is_undefined():
    out = volatility_regime(tr_series(["0", "0", "0", "0", "5"]), 1, 3)
    assert set(out.regimes) == {Regime.UNDEFINED} and set(out.ratios) == {None}  # a 5 after zeros stays undefined


def test_regime_matches_exact_reference():
    r = random.Random(6)  # noqa: S311
    rows = []
    for _ in range(200):
        c = r.uniform(50, 150)
        rows.append((f"{c + r.uniform(0, 5):.4f}", f"{c - r.uniform(0, 5):.4f}", f"{c:.4f}"))
    ref = ref_atr(rows, 14)
    pct = [None if a is None else 100 * a / Fraction(rows[i][2]) for i, a in enumerate(ref)]
    got = volatility_regime(rows_series(rows), 14, 20)
    seen = set()
    for i in range(200):
        if i < 34:
            assert got.regimes[i] is Regime.UNDEFINED and got.ratios[i] is None
            continue
        ratio = pct[i] / statistics.median(pct[i - 20:i])
        want = Regime.NORMAL
        if ratio < Fraction(3, 4):
            want = Regime.CONTRACTION
        elif ratio > Fraction(3, 2):
            want = Regime.EXPANSION
        assert abs(got.ratios[i] - float(ratio)) < 1e-9 and got.regimes[i] is want
        seen.add(want)
    assert len(seen) >= 2  # the random data actually exercised more than one class


# ---------- parameters and output contract ----------

def test_invalid_parameters():
    s = closes_series(["1", "2", "3"])
    for bad in (0, -1, 1.5, True, None):
        with pytest.raises(InvalidParameter):
            volume_sma(s, bad)
        with pytest.raises(InvalidParameter):
            relative_volume(s, bad)
        with pytest.raises(InvalidParameter):
            atr_percent(s, bad)
        with pytest.raises(InvalidParameter):
            volatility_regime(s, bad)
    with pytest.raises(InvalidParameter):
        historical_volatility(s, 1)  # a sample deviation needs two returns
    with pytest.raises(InvalidParameter):
        historical_volatility(s, 2, annualize=1)  # type: ignore[arg-type]
    for lo, hi in ((0, 1.5), (-1, 1.5), (0.75, 0.75), (1.5, 0.75), (float("nan"), 2), (0.5, float("inf")), (True, 2)):
        with pytest.raises(InvalidParameter):
            volatility_regime(s, 1, 1, lo, hi)


def test_insufficient_history():
    s = closes_series(["1", "2", "3"])
    assert volume_sma(s, 5).values == (None,) * 3 and relative_volume(s, 3).values == (None,) * 3
    assert historical_volatility(s, 5).values == (None,) * 3
    assert set(volatility_regime(s).regimes) == {Regime.UNDEFINED}


def all_outputs(s: Series):
    reg = volatility_regime(s, 5, 8)
    return [volume_sma(s, 5).values, relative_volume(s, 5).values, atr_percent(s, 5).values,
            historical_volatility(s, 5).values, historical_volatility(s, 5, True).values, reg.regimes, reg.ratios]


def hlcv_series(vals: list[str], vols: list[str]) -> Series:
    return build_series([candle(i, v, high=f"{float(v) + 1}", low=f"{float(v) - 1}", volume=q)
                         for i, (v, q) in enumerate(zip(vals, vols, strict=True))], NOW)


def test_alignment_and_immutability():
    s = hlcv_series(rnd(7, 60), rnd(8, 60, 0, 100))
    for out in (volume_sma(s), relative_volume(s), atr_percent(s), historical_volatility(s), volatility_regime(s)):
        assert len(out) == len(s) and out.open_time_ms == s.open_time_ms
        assert out.available_at_ms == s.available_at_ms and out.source_fingerprint == s.fingerprint
        assert out.timeframe == s.timeframe
    with pytest.raises(AttributeError):
        volatility_regime(s).regimes = ()  # type: ignore[misc]
    assert set(Regime) == {Regime.CONTRACTION, Regime.NORMAL, Regime.EXPANSION, Regime.UNDEFINED}


def test_prefix_invariance_bit_exact():
    vals, vols = rnd(9, 70), rnd(10, 70, 0, 100)
    full = all_outputs(hlcv_series(vals, vols))
    for k in range(1, 71):
        for got, want in zip(all_outputs(hlcv_series(vals[:k], vols[:k])), full, strict=True):
            assert got == want[:k]


def test_future_poisoning():
    vals, vols = rnd(11, 70), rnd(12, 70, 0, 100)
    base = all_outputs(hlcv_series(vals, vols))
    for k in (15, 35, 69):
        pv = vals[:k] + ["900000" if j % 2 else "5" for j in range(70 - k)]
        pq = vols[:k] + ["0" if j % 2 else "1000000" for j in range(70 - k)]
        for got, want in zip(all_outputs(hlcv_series(pv, pq)), base, strict=True):
            assert got[:k] == want[:k]


def test_determinism():
    vals, vols = rnd(13, 1000, 10, 20), rnd(14, 1000, 0, 100)
    assert all_outputs(hlcv_series(vals, vols)) == all_outputs(hlcv_series(vals, vols))


# ---------- M3.9: spikes, OBV trend, VWAP deviation, confirmed divergence ----------

import dataclasses as _dc  # noqa: E402

from tests.test_analytics_more_indicators import make, random_rows  # noqa: E402
from tradeplat.analytics.volume import (  # noqa: E402
    DivergenceKind,
    ObvDirection,
    divergence_events,
    obv_trend,
    volume_spikes,
    vwap_deviation,
)


def test_volume_spike_threshold_equality_zero_baseline_and_warmup():
    s = with_volume(["10", "10", "10", "20", "19.99", "0", "0", "0", "5"])
    out = volume_spikes(s, 3, 2.0)
    assert out.is_spike == (False, False, False, True, False, False, False, False, False)  # 20/10 = 2.0 counts
    assert out.ratio.values[:3] == (None, None, None) and out.ratio.values[8] is None  # zero baseline: no ratio
    assert volume_spikes(s, 3, 2.1).is_spike[3] is False
    assert volume_spikes(s).is_spike == (False,) * 9  # default 20-bar warm-up is longer than the data


@pytest.mark.parametrize("bad", [0, -1.0, math.inf, math.nan, True, None, "2"])
def test_volume_spike_invalid_threshold(bad):
    with pytest.raises(InvalidParameter):
        volume_spikes(with_volume(["1"] * 5), 2, bad)
    with pytest.raises(InvalidParameter):
        volume_spikes(with_volume(["1"] * 5), 0, 2.0)


def test_obv_trend_up_down_flat_and_warmup():
    s = closes_series(["1", "2", "3", "2", "1", "1", "1"])  # volume 1 each: OBV 0 1 2 1 0 0 0
    out = obv_trend(s, 2)
    assert out.directions == (ObvDirection.UNDEFINED, ObvDirection.UNDEFINED, ObvDirection.UP, ObvDirection.FLAT,
                              ObvDirection.DOWN, ObvDirection.DOWN, ObvDirection.FLAT)
    assert out.open_time_ms == s.open_time_ms and out.available_at_ms == s.available_at_ms
    assert out.source_fingerprint == s.fingerprint and len(out) == 7
    assert set(obv_trend(s).directions) == {ObvDirection.UNDEFINED}
    with pytest.raises(InvalidParameter):
        obv_trend(s, 0)


def test_vwap_deviation_known_values_and_session_reset():
    start = 1_700_000_000_000 // 86_400_000 * 86_400_000 - 2 * 3_600_000
    rows = [("11", "9", "10", "1"), ("21", "19", "20", "3"), ("31", "29", "30", "2"), ("41", "39", "40", "0")]
    out = vwap_deviation(make(rows, start=start)).values
    close_to(out, [0.0, 100 * (20 - 17.5) / 17.5, 0.0, 100 * (40 - 30) / 30])  # new UTC day resets at row 2
    assert vwap_deviation(make([("11", "9", "10", "0")])).values == (None,)  # zero volume: no VWAP, no deviation


def hl(rows):  # (high, low, close, volume) -> series
    return build_series([candle(i, c, high=h, low=lo, volume=v) for i, (h, lo, c, v) in enumerate(rows)], NOW)


BEAR = [("10", "9", "9.5", "1"), ("12", "10", "11", "5"), ("11", "9", "10", "5"), ("13", "10", "12", "1"),
        ("12", "9", "10", "9")]  # high 12 (OBV 5) then high 13 (OBV 1)
BULL = [("11", "10", "10.5", "1"), ("10", "8", "9", "5"), ("12", "9", "11", "1"), ("11", "7", "10", "0"),
        ("12", "9", "11", "1")]  # low 8 (OBV -5) then low 7 (OBV -4)


def test_bearish_and_bullish_divergence_hand_checked():
    (e,) = divergence_events(hl(BEAR), 1, 1)
    assert (e.kind, e.first_price, e.second_price, e.first_obv, e.second_obv) == (DivergenceKind.BEARISH, 12.0, 13.0,
                                                                                  5.0, 1.0)
    s = hl(BEAR)
    assert e.confirmed_index == 4 and e.available_at_ms == s.available_at_ms[4]  # pivot at 3 + right 1
    assert (e.first_pivot_open_ms, e.second_pivot_open_ms) == (s.open_time_ms[1], s.open_time_ms[3])
    (b,) = divergence_events(hl(BULL), 1, 1)
    assert (b.kind, b.first_price, b.second_price, b.first_obv, b.second_obv) == (DivergenceKind.BULLISH, 8.0, 7.0,
                                                                                  -5.0, -4.0)


def test_equal_price_or_equal_obv_is_not_divergence():
    equal_price = [BEAR[0], BEAR[1], BEAR[2], ("12", "10", "12", "1"), BEAR[4]]
    equal_obv = [BEAR[0], BEAR[1], BEAR[2], ("13", "10", "12", "5"), BEAR[4]]  # OBV 5 at both highs
    assert divergence_events(hl(equal_price), 1, 1) == () and divergence_events(hl(equal_obv), 1, 1) == ()
    same_direction = [BEAR[0], BEAR[1], BEAR[2], ("13", "10", "12", "9"), BEAR[4]]  # OBV rises with price
    assert divergence_events(hl(same_direction), 1, 1) == ()


def test_no_divergence_before_the_second_pivot_is_confirmed():
    assert divergence_events(hl(BEAR[:4]), 1, 1) == ()  # the high at index 3 needs bar 4 to close
    assert len(divergence_events(hl(BEAR), 1, 1)) == 1


def _strip(events):
    return [_dc.replace(e, source_fingerprint="") for e in events]


def test_divergence_prefix_invariance_append_only_and_future_poisoning():
    rows = random_rows(21, 160)
    full = divergence_events(make(rows), 2, 2)
    assert len(full) > 0  # the fixture really produces events
    for k in range(1, 161):
        part = _strip(divergence_events(make(rows[:k]), 2, 2))
        assert part == _strip([e for e in full if e.confirmed_index < k])  # same events, none added or changed later
    for k in (40, 90):
        poisoned = rows[:k] + [("900000", "5", "450000", "1000000") if j % 2 else ("60", "1", "30", "0")
                               for j in range(160 - k)]
        got = _strip(divergence_events(make(poisoned), 2, 2))
        assert [e for e in got if e.confirmed_index < k] == _strip([e for e in full if e.confirmed_index < k])
    assert [e.confirmed_index for e in full] == sorted(e.confirmed_index for e in full)
    assert full == divergence_events(make(rows), 2, 2)  # deterministic
    with pytest.raises(_dc.FrozenInstanceError):
        full[0].kind = DivergenceKind.BULLISH  # type: ignore[misc]


def test_other_m39_outputs_prefix_invariant_and_poison_safe():
    rows = random_rows(22, 80)
    full = (volume_spikes(make(rows), 5, 1.5), obv_trend(make(rows), 5), vwap_deviation(make(rows)))
    for k in (10, 33, 60):
        part = (volume_spikes(make(rows[:k]), 5, 1.5), obv_trend(make(rows[:k]), 5), vwap_deviation(make(rows[:k])))
        assert part[0].is_spike == full[0].is_spike[:k] and part[0].ratio.values == full[0].ratio.values[:k]
        assert part[1].directions == full[1].directions[:k] and part[2].values == full[2].values[:k]
