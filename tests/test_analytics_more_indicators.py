"""M3.8: ADX, VWAP, OBV, Stochastic RSI, CCI, Donchian. Hand-worked cases plus independent exact references."""
import math
import random
from fractions import Fraction

import pytest

from tests.test_analytics_foundation import NOW, candle
from tests.test_analytics_indicators import close_to, ref_rsi
from tradeplat.analytics.errors import InvalidParameter
from tradeplat.analytics.indicators.adx import adx
from tradeplat.analytics.indicators.cci import cci
from tradeplat.analytics.indicators.donchian import donchian
from tradeplat.analytics.indicators.obv import obv
from tradeplat.analytics.indicators.stoch_rsi import stoch_rsi
from tradeplat.analytics.indicators.vwap import vwap
from tradeplat.analytics.series import Series, build_series
from tradeplat.core.timeframes import Timeframe

H1, D1, W1, M5 = Timeframe.H1, Timeframe.D1, Timeframe.W1, Timeframe.M5
DAY0 = D1.floor(1_699_999_200_000)
WEEK0 = W1.floor(1_699_999_200_000)
HOUR = H1.duration_ms
Row = tuple[str, str, str, str]  # high, low, close, volume


def make(rows: list[Row], tf: Timeframe = H1, start: int | None = None) -> Series:
    t0 = DAY0 if start is None else start
    return build_series([candle(i, c, high=h, low=lo, volume=v, tf=tf, open_time_ms=t0 + i * tf.duration_ms)
                         for i, (h, lo, c, v) in enumerate(rows)], NOW * 4)


def random_rows(seed: int, n: int, vol: bool = True) -> list[Row]:
    r = random.Random(seed)  # noqa: S311
    v, out = 100.0, []
    for _ in range(n):
        v = max(20.0, v + r.uniform(-3, 3))
        out.append((f"{v + r.uniform(0, 2):.4f}", f"{v - r.uniform(0, 2):.4f}", f"{v:.4f}",
                    f"{r.uniform(0, 50):.3f}" if vol else "1"))
    return out


# ---------- ADX ----------

def test_adx_hand_checked():
    # n = 2: TR 2 2 2 2; +DM 1 1 0 1; -DM 0 0 1 0. Index 2: smoothed (4, 2, 0): +DI 50, -DI 0, DX 100.
    # Index 3: (4, 1, 1):
    # DI 25/25, DX 0, ADX = (100 + 0) / 2 = 50. Index 4: (4, 1.5, .5): DI 37.5/12.5, DX 50, ADX = (50 + 50) / 2 = 50
    rows = [("10", "8", "9", "1"), ("11", "9", "10", "1"), ("12", "10", "11", "1"), ("11", "9", "10", "1"),
            ("12", "10", "11", "1")]
    out = adx(make(rows), 2)
    assert out.adx.values == (None, None, None, 50.0, 50.0)
    assert out.plus_di.values == (None, None, 50.0, 25.0, 37.5)
    assert out.minus_di.values == (None, None, 0.0, 25.0, 12.5)


def ref_adx(rows: list[Row], n: int):
    h, lo, c = ([Fraction(r[k]) for r in rows] for k in (0, 1, 2))
    size = len(rows)
    tr, pdm, mdm = [Fraction(0)] * size, [Fraction(0)] * size, [Fraction(0)] * size
    for i in range(1, size):
        tr[i] = max(h[i] - lo[i], abs(h[i] - c[i - 1]), abs(lo[i] - c[i - 1]))
        up, down = h[i] - h[i - 1], lo[i - 1] - lo[i]
        pdm[i] = up if (up > down and up > 0) else Fraction(0)
        mdm[i] = down if (down > up and down > 0) else Fraction(0)
    adx_out: list[Fraction | None] = [None] * size
    pdi: list[Fraction | None] = [None] * size
    mdi: list[Fraction | None] = [None] * size
    if size <= n:
        return adx_out, pdi, mdi
    st, sp, sm = sum(tr[1:n + 1], Fraction(0)), sum(pdm[1:n + 1], Fraction(0)), sum(mdm[1:n + 1], Fraction(0))
    dxs: list[Fraction] = []
    for i in range(n, size):
        if i > n:
            st, sp, sm = st - st / n + tr[i], sp - sp / n + pdm[i], sm - sm / n + mdm[i]
        a = 100 * sp / st if st else Fraction(0)
        b = 100 * sm / st if st else Fraction(0)
        pdi[i], mdi[i] = a, b
        dxs.append(100 * abs(a - b) / (a + b) if (a + b) else Fraction(0))
        if i == 2 * n - 1:
            adx_out[i] = sum(dxs, Fraction(0)) / n
        elif i > 2 * n - 1:
            adx_out[i] = (adx_out[i - 1] * (n - 1) + dxs[-1]) / n
    return adx_out, pdi, mdi


def test_adx_matches_exact_reference_and_warmup():
    rows = random_rows(1, 160)
    for n in (1, 2, 5, 14):
        a, p, m = ref_adx(rows, n)
        out = adx(make(rows), n)
        close_to(out.adx.values, a)
        close_to(out.plus_di.values, p)
        close_to(out.minus_di.values, m)
    out = adx(make(rows))
    assert [v is None for v in out.adx.values].index(False) == 27  # 2 * 14 - 1
    assert [v is None for v in out.plus_di.values].index(False) == 14
    assert all(0.0 <= v <= 100.0 for v in out.adx.values[27:] if v is not None)


def test_adx_flat_market_is_neutral_zero():
    out = adx(make([("5", "5", "5", "1")] * 12), 3)
    assert out.adx.values[5:] == (0.0,) * 7 and out.plus_di.values[3:] == (0.0,) * 9


# ---------- VWAP ----------

def test_vwap_resets_at_the_utc_day_and_handles_zero_volume():
    start = DAY0 - 2 * HOUR  # 22:00, 23:00, then three candles of the next UTC day, then a zero-volume day start
    rows = [("11", "9", "10", "1"), ("21", "19", "20", "3"),  # day A: 10 then (10 + 60) / 4
            ("31", "29", "30", "2"), ("41", "39", "40", "0"), ("51", "49", "50", "3")]  # day B: 30, 30, (60 + 150) / 5
    out = vwap(make(rows, start=start)).values
    close_to(out, [10.0, 17.5, 30.0, 30.0, 42.0])
    zero_first = vwap(make([("11", "9", "10", "0"), ("21", "19", "20", "5")], start=DAY0)).values
    assert zero_first == (None, 20.0)  # zero cumulative volume has no VWAP, a later candle recovers


def test_vwap_session_reset_is_not_a_rolling_window():
    rows = [(str(c + 1), str(c - 1), str(c), "1") for c in range(10, 10 + 30)]
    out = vwap(make(rows, start=DAY0)).values  # 30 hourly candles from midnight: the 25th starts a new day
    assert out[24] == 10 + 24 and abs(out[23] - sum(range(10, 34)) / 24) < 1e-12 and out[0] == 10


def test_vwap_on_daily_and_weekly_candles_is_each_candles_typical_price():
    rows = [("12", "6", "9", "5"), ("18", "12", "15", "1"), ("24", "18", "21", "0")]
    assert vwap(make(rows, D1, DAY0)).values == (9.0, 15.0, None)
    assert vwap(make(rows, W1, WEEK0)).values == (9.0, 15.0, None)


def test_vwap_matches_exact_reference_across_days():
    rows = random_rows(2, 120)
    s = make(rows, M5, DAY0 + 220 * M5.duration_ms)  # crosses a UTC midnight
    got = vwap(s).values
    for i, g in enumerate(got):
        day = s.open_time_ms[i] // 86_400_000
        idx = [j for j in range(i + 1) if s.open_time_ms[j] // 86_400_000 == day]
        num = sum(((Fraction(rows[j][0]) + Fraction(rows[j][1]) + Fraction(rows[j][2])) / 3 * Fraction(rows[j][3])
                   for j in idx), Fraction(0))
        den = sum((Fraction(rows[j][3]) for j in idx), Fraction(0))
        want = None if den == 0 else num / den
        assert (g is None) == (want is None) and (g is None or abs(g - float(want)) < 1e-9 * max(1.0, float(want)))
    assert len({t // 86_400_000 for t in s.open_time_ms}) == 2  # the fixture really spans two days


# ---------- OBV ----------

def test_obv_hand_checked_with_zero_volume():
    rows = [("10", "10", "10", "5"), ("11", "11", "11", "3"), ("11", "11", "11", "4"), ("9", "9", "9", "2"),
            ("12", "12", "12", "7"), ("11", "11", "11", "0")]
    assert obv(make(rows)).values == (0.0, 3.0, 3.0, 1.0, 8.0, 8.0)
    # first 0; up adds; equal keeps; down subtracts; zero volume changes nothing


def test_obv_monotonic_and_reference():
    up = [(str(i + 1), str(i + 1), str(i + 1), "2") for i in range(6)]
    assert obv(make(up)).values == (0.0, 2.0, 4.0, 6.0, 8.0, 10.0)
    rows = random_rows(3, 200)
    got = obv(make(rows)).values
    total, want = Fraction(0), [Fraction(0)]
    for i in range(1, 200):
        c0, c1, v = Fraction(rows[i - 1][2]), Fraction(rows[i][2]), Fraction(rows[i][3])
        total += v if c1 > c0 else -v if c1 < c0 else 0
        want.append(total)
    close_to(got, want)


# ---------- Stochastic RSI ----------

def ref_stoch(vals: list[str], r: int, w: int, ks: int, ds: int):
    rsis = ref_rsi(vals, r)
    size = len(vals)
    raw: list[Fraction | None] = [None] * size
    for i in range(r + w - 1, size):
        window = [x for x in rsis[i - w + 1:i + 1] if x is not None]
        lo, hi = min(window), max(window)
        raw[i] = Fraction(50) if hi == lo else 100 * (rsis[i] - lo) / (hi - lo)

    def smooth(src: list[Fraction | None], n: int):
        out: list[Fraction | None] = [None] * size
        for i in range(size):
            window = src[max(0, i - n + 1):i + 1]
            if len(window) == n and all(x is not None for x in window):
                out[i] = sum(window, Fraction(0)) / n
        return out

    k = smooth(raw, ks)
    return raw, k, smooth(k, ds)


def test_stoch_rsi_matches_exact_reference_and_warmup_indices():
    closes = [f"{x / 10:.4f}" for x in random.Random(4).sample(range(500, 1500), 120)]  # noqa: S311
    s = build_series([candle(i, c) for i, c in enumerate(closes)], NOW * 4)
    for args in ((14, 14, 3, 3), (2, 3, 2, 2), (5, 4, 1, 1)):
        raw, k, d = ref_stoch(closes, *args)
        out = stoch_rsi(s, *args)
        close_to(out.raw.values, raw)
        close_to(out.k.values, k)
        close_to(out.d.values, d)
    out = stoch_rsi(s)
    first = [[v is None for v in o.values].index(False) for o in (out.raw, out.k, out.d)]
    assert first == [27, 29, 31]
    assert all(0.0 <= v <= 100.0 for o in (out.raw, out.k, out.d) for v in o.values if v is not None)


def test_stoch_rsi_zero_range_is_neutral_and_not_filled_early():
    flat = build_series([candle(i, "7") for i in range(40)], NOW * 4)  # RSI is 50 everywhere: zero range
    out = stoch_rsi(flat)
    assert out.raw.values[:27] == (None,) * 27 and out.raw.values[27:] == (50.0,) * 13
    assert out.k.values[:29] == (None,) * 29 and out.d.values[:31] == (None,) * 31
    assert out.k.values[29:] == (50.0,) * 11 and out.d.values[31:] == (50.0,) * 9
    rising = build_series([candle(i, str(i + 1)) for i in range(40)], NOW * 4)  # RSI is 100 everywhere
    assert set(stoch_rsi(rising).raw.values[27:]) == {50.0}


# ---------- CCI ----------

def test_cci_hand_checked_and_zero_deviation():
    # n = 3, typical prices 1 2 6: mean 3, mean deviation (2 + 1 + 3) / 3 = 2, CCI = (6 - 3) / (0.015 * 2) = 100
    rows = [(c, c, c, "1") for c in ("1", "2", "6")]
    close_to(cci(make(rows), 3).values, [None, None, 100.0])
    assert cci(make([("0.1", "0.1", "0.1", "1")] * 25), 20).values[19:] == (0.0,) * 6  # float-noise safe


def test_cci_matches_exact_reference():
    rows = random_rows(5, 150)
    tp = [(Fraction(h) + Fraction(lo) + Fraction(c)) / 3 for h, lo, c, _ in rows]
    for n in (1, 5, 20):
        want: list[Fraction | None] = []
        for i in range(len(rows)):
            if i < n - 1:
                want.append(None)
                continue
            w = tp[i - n + 1:i + 1]
            mean = sum(w, Fraction(0)) / n
            dev = sum((abs(x - mean) for x in w), Fraction(0)) / n
            want.append(Fraction(0) if dev == 0 else (tp[i] - mean) / (Fraction(15, 1000) * dev))
        close_to(cci(make(rows), n).values, want, 1e-8)


# ---------- Donchian ----------

def test_donchian_includes_the_current_candle_and_matches_brute_force():
    rows = [("10", "8", "9", "1"), ("12", "9", "10", "1"), ("11", "7", "8", "1"), ("15", "10", "12", "1")]
    out = donchian(make(rows), 3)
    assert out.upper.values == (None, None, 12.0, 15.0)  # the last window includes the current high 15
    assert out.lower.values == (None, None, 7.0, 7.0)
    assert out.middle.values == (None, None, 9.5, 11.0)
    big = random_rows(6, 100)
    s = make(big)
    d = donchian(s, 20)
    for i in range(19, 100):
        hi = max(Fraction(r[0]) for r in big[i - 19:i + 1])
        lo = min(Fraction(r[1]) for r in big[i - 19:i + 1])
        assert d.upper.values[i] == float(hi) and d.lower.values[i] == float(lo)
        assert d.middle.values[i] == (float(hi) + float(lo)) / 2


# ---------- common behaviour ----------

def all_outputs(s: Series):
    a, st, dn = adx(s, 5), stoch_rsi(s, 5, 5, 2, 2), donchian(s, 5)
    return [o.values for o in (a.adx, a.plus_di, a.minus_di, vwap(s), obv(s), st.raw, st.k, st.d, cci(s, 5),
                               dn.upper, dn.middle, dn.lower)]


def test_alignment_metadata_and_immutability():
    s = make(random_rows(7, 60))
    for o in (adx(s).adx, vwap(s), obv(s), stoch_rsi(s).k, cci(s), donchian(s).middle):
        assert len(o) == len(s) and o.open_time_ms == s.open_time_ms and o.available_at_ms == s.available_at_ms
        assert o.source_fingerprint == s.fingerprint and o.timeframe == s.timeframe
        assert all(v is None or math.isfinite(v) for v in o.values)
    with pytest.raises(AttributeError):
        adx(s).adx = None  # type: ignore[misc]


@pytest.mark.parametrize("bad", [0, -1, 1.5, True, None])
def test_invalid_parameters(bad):
    s = make(random_rows(8, 40))
    for fn in (adx, cci, donchian):
        with pytest.raises(InvalidParameter):
            fn(s, bad)
    for args in ((bad, 3, 3, 3), (3, bad, 3, 3), (3, 3, bad, 3), (3, 3, 3, bad)):
        with pytest.raises(InvalidParameter):
            stoch_rsi(s, *args)


def test_insufficient_history():
    s = make(random_rows(9, 5))
    assert set(adx(s, 14).adx.values) == {None} and set(cci(s, 20).values) == {None}
    assert set(donchian(s, 20).upper.values) == {None} and set(stoch_rsi(s).raw.values) == {None}
    assert len(obv(s)) == 5 and len(vwap(s)) == 5


def test_extreme_finite_inputs():
    rows = [(f"{10 ** 15 + i * 3}", f"{10 ** 15 - i}", f"{10 ** 15 + i}", f"{10 ** 12}") for i in range(60)]
    for values in all_outputs(make(rows)):
        assert all(v is None or math.isfinite(v) for v in values)
    tiny = [("0.00000002", "0.00000001", "0.000000015", "0.00000001")] * 40
    for values in all_outputs(make(tiny)):
        assert all(v is None or math.isfinite(v) for v in values)


def rows_with(rows: list[Row], k: int) -> list[Row]:
    return rows[:k] + [("900000", "5", "450000", "1000000") if j % 2 else ("60", "1", "30", "0")
                       for j in range(len(rows) - k)]


def test_prefix_invariance_bit_exact():
    rows = random_rows(10, 90)
    full = all_outputs(make(rows, M5, DAY0 + 250 * M5.duration_ms))  # spans a UTC midnight, so VWAP resets inside
    for k in range(1, 91):
        part = all_outputs(make(rows[:k], M5, DAY0 + 250 * M5.duration_ms))
        for got, want in zip(part, full, strict=True):
            assert got == want[:k]


def test_future_poisoning():
    rows = random_rows(11, 90)
    base = all_outputs(make(rows, M5, DAY0 + 250 * M5.duration_ms))
    for k in (20, 45, 80):
        poisoned = all_outputs(make(rows_with(rows, k), M5, DAY0 + 250 * M5.duration_ms))
        for got, want in zip(poisoned, base, strict=True):
            assert got[:k] == want[:k]


def test_determinism():
    rows = random_rows(12, 1000)
    assert all_outputs(make(rows)) == all_outputs(make(rows))
