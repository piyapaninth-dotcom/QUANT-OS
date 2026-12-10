"""M3.3: RSI, ATR, MACD, Bollinger and the widened fingerprint. References are hand-checked numbers and exact
Fraction calculations written separately from the implementation."""
import math
import random
from datetime import UTC, datetime
from decimal import Decimal
from fractions import Fraction

import pytest

from tests.test_analytics_foundation import NOW, candle, closes
from tradeplat.analytics.errors import InvalidParameter
from tradeplat.analytics.indicators.atr import atr
from tradeplat.analytics.indicators.bollinger import bollinger
from tradeplat.analytics.indicators.macd import macd
from tradeplat.analytics.indicators.rsi import rsi
from tradeplat.analytics.series import Series, _fingerprint, build_series
from tradeplat.core.timeframes import Timeframe
from tradeplat.market_data.models import Exchange


def S(values: list[str]) -> Series:
    return build_series(closes(values), NOW)


def bars(rows: list[tuple[str, str, str]]) -> Series:
    """(high, low, close) rows."""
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


# ---------- exact references (Fractions) ----------

def ref_rsi(vals: list[str], n: int) -> list[Fraction | None]:
    x = [Fraction(v) for v in vals]
    d = [x[i] - x[i - 1] for i in range(1, len(x))]
    out: list[Fraction | None] = [None] * len(x)
    if len(x) <= n:
        return out
    g = sum((max(v, 0) for v in d[:n]), Fraction(0)) / n
    lo = sum((max(-v, 0) for v in d[:n]), Fraction(0)) / n
    for i in range(n, len(x)):
        if i > n:
            g = (g * (n - 1) + max(d[i - 1], 0)) / n
            lo = (lo * (n - 1) + max(-d[i - 1], 0)) / n
        out[i] = Fraction(50) if g + lo == 0 else 100 - 100 / (1 + g / lo) if lo != 0 else Fraction(100)
    return out


def ref_atr(rows: list[tuple[str, str, str]], n: int) -> list[Fraction | None]:
    h, lo, c = ([Fraction(r[k]) for r in rows] for k in range(3))
    tr = [max(h[i] - lo[i], abs(h[i] - c[i - 1]), abs(lo[i] - c[i - 1])) for i in range(1, len(c))]  # tr[k]: index k+1
    out: list[Fraction | None] = [None] * len(c)
    if len(c) <= n:
        return out
    a = sum(tr[:n], Fraction(0)) / n
    out[n] = a
    for i in range(n + 1, len(c)):
        a = (a * (n - 1) + tr[i - 1]) / n
        out[i] = a
    return out


def ref_ema(x: list[Fraction], n: int) -> list[Fraction | None]:
    out: list[Fraction | None] = [None] * len(x)
    if len(x) < n:
        return out
    a = Fraction(2, n + 1)
    p = sum(x[:n], Fraction(0)) / n
    out[n - 1] = p
    for i in range(n, len(x)):
        p = a * x[i] + (1 - a) * p
        out[i] = p
    return out


def ref_macd(vals: list[str], f: int, s: int, g: int):
    x = [Fraction(v) for v in vals]
    ef, es = ref_ema(x, f), ref_ema(x, s)
    line = [None if a is None or b is None else a - b for a, b in zip(ef, es, strict=True)]
    valid = [v for v in line if v is not None]
    sig_valid = ref_ema(valid, g)
    sig = [None] * (len(line) - len(valid)) + sig_valid
    hist = [None if a is None or b is None else a - b for a, b in zip(line, sig, strict=True)]
    return line, sig, hist


def ref_bollinger(vals: list[str], n: int, k: Fraction):
    x = [Fraction(v) for v in vals]
    mid, std = [], []
    for i in range(len(x)):
        if i < n - 1:
            mid.append(None)
            std.append(None)
            continue
        w = x[i - n + 1:i + 1]
        m = sum(w, Fraction(0)) / n
        var = sum(((v - m) ** 2 for v in w), Fraction(0)) / n  # population: divide by n
        mid.append(m)
        std.append(var)  # variance; sqrt is taken in float below
    return mid, std


# ---------- RSI ----------

def test_rsi_hand_checked():
    # n=2, closes 10 11 10 12: changes +1 -1 +2. Index 2: gain .5 loss .5 -> 50. Index 3: gain 1.25, loss .25 -> 83.33
    out = rsi(S(["10", "11", "10", "12"]), 2).values
    assert out[:2] == (None, None) and out[2] == 50.0 and abs(out[3] - 100 * 1.25 / 1.5) < 1e-12


def test_rsi_monotonic_and_constant():
    assert rsi(S([str(i) for i in range(1, 30)]), 14).values[14:] == (100.0,) * 15
    assert rsi(S([str(i) for i in range(30, 1, -1)]), 14).values[14:] == (0.0,) * 15
    out = rsi(S(["5"] * 20), 14).values
    assert out[:14] == (None,) * 14 and out[14:] == (50.0,) * 6


def test_rsi_matches_exact_reference():
    for seed, n in ((1, 14), (2, 5), (3, 1)):
        vals = rnd(seed, 250)
        close_to(rsi(S(vals), n).values, ref_rsi(vals, n))


def test_rsi_in_range_and_default_period():
    out = rsi(S(rnd(4, 100))).values
    assert out[:14] == (None,) * 14 and all(0.0 <= v <= 100.0 for v in out[14:])


# ---------- ATR ----------

ROWS = [("11", "9", "10"), ("12", "10", "11"), ("15", "13", "14"), ("14", "12", "13")]


def test_atr_hand_checked():
    # TR1 = 2, TR2 = max(2, |15-11|, |13-11|) = 4, TR3 = max(2, 0, |12-14|) = 2. n=2: idx2 = 3; idx3 = (3 + 2) / 2
    assert atr(bars(ROWS), 2).values == (None, None, 3.0, 2.5)


def test_atr_gap_uses_previous_close():
    # a gap up: high-low is 1 but the true range is 10
    assert atr(bars([("10", "9", "10"), ("21", "20", "20")]), 1).values == (None, 11.0)


def test_atr_matches_exact_reference():
    r = random.Random(5)  # noqa: S311
    rows = []
    for _ in range(200):
        c = r.uniform(50, 150)
        rows.append((f"{c + r.uniform(0, 5):.4f}", f"{c - r.uniform(0, 5):.4f}", f"{c:.4f}"))
    for n in (1, 3, 14):
        close_to(atr(bars(rows), n).values, ref_atr(rows, n))


def test_atr_constant_is_zero():
    assert atr(S(["9"] * 8), 3).values == (None, None, None, 0.0, 0.0, 0.0, 0.0, 0.0)


# ---------- MACD ----------

def test_macd_hand_checked():
    # fast 2, slow 3, signal 2 on 1 2 3 4 5 7: line (from idx 2) .5 .5 .5 2/3*... see derivation in the review notes
    m = macd(S(["1", "2", "3", "4", "5", "7"]), 2, 3, 2)
    close_to(m.line.values, [None, None, 0.5, 0.5, 0.5, 6.1666666666666667 - 5.5])
    close_to(m.signal.values, [None, None, None, 0.5, 0.5, (2 / 3) * (0.6666666666666667) + 0.5 / 3])
    # hand value: 2/3 - (2/3 * 2/3 + 0.5/3) = 1/18
    close_to(m.histogram.values, [None, None, None, 0.0, 0.0, 1 / 18])


def test_macd_default_warmup():
    m = macd(S(rnd(6, 60)))
    assert [v is None for v in m.line.values].index(False) == 25
    assert [v is None for v in m.signal.values].index(False) == 33
    assert [v is None for v in m.histogram.values].index(False) == 33
    assert m.line.values[24] is None and m.signal.values[32] is None


def test_macd_matches_exact_reference():
    for seed, args in ((7, (12, 26, 9)), (8, (3, 7, 4)), (9, (1, 2, 1))):
        vals = rnd(seed, 200)
        line, sig, hist = ref_macd(vals, *args)
        m = macd(S(vals), *args)
        close_to(m.line.values, line)
        close_to(m.signal.values, sig)
        close_to(m.histogram.values, hist)


def test_macd_short_input_all_none():
    m = macd(S(rnd(1, 20)))
    assert set(m.line.values) == {None} == set(m.signal.values) == set(m.histogram.values)
    m = macd(S(rnd(1, 30)))
    assert m.line.values[25] is not None and set(m.signal.values) == {None}


# ---------- Bollinger ----------

def test_bollinger_hand_checked():
    b = bollinger(S(["1", "2", "3"]), 3, 2)
    sd = math.sqrt(2 / 3)  # population: ((1)^2 + 0 + (1)^2) / 3
    assert b.middle.values == (None, None, 2.0)
    close_to(b.upper.values, [None, None, 2 + 2 * sd])
    close_to(b.lower.values, [None, None, 2 - 2 * sd])


def test_bollinger_matches_exact_reference():
    vals = rnd(10, 150)
    mid, var = ref_bollinger(vals, 20, Fraction(2))
    b = bollinger(S(vals), 20, 2.0)
    close_to(b.middle.values, mid)
    pairs = list(zip(mid, var, strict=True))
    close_to(b.upper.values, [None if m is None else float(m) + 2 * math.sqrt(float(v)) for m, v in pairs])
    close_to(b.lower.values, [None if m is None else float(m) - 2 * math.sqrt(float(v)) for m, v in pairs])


def test_bollinger_constant_and_zero_multiplier():
    b = bollinger(S(["4"] * 6), 3, 2)
    assert b.upper.values[2:] == b.middle.values[2:] == b.lower.values[2:] == (4.0,) * 4
    z = bollinger(S(rnd(2, 30)), 5, 0)
    assert z.upper.values == z.middle.values == z.lower.values


def test_bollinger_numerically_stable_with_large_offset():
    vals = [f"{1_000_000_000 + i % 7}" for i in range(60)]  # tiny spread on a huge level: naive E[x^2]-E[x]^2 fails
    mid, var = ref_bollinger(vals, 20, Fraction(2))
    b = bollinger(S(vals), 20, 1)
    for u, m, v in zip(b.upper.values[19:], mid[19:], var[19:], strict=True):
        assert abs((u - float(m)) - math.sqrt(float(v))) < 1e-6


# ---------- parameters, alignment, immutability ----------

@pytest.mark.parametrize("bad", [0, -1, 1.5, True, None])
def test_bad_periods(bad):
    s = S(["1", "2", "3"])
    for fn in (rsi, atr, bollinger):
        with pytest.raises(InvalidParameter):
            fn(s, bad)
    with pytest.raises(InvalidParameter):
        macd(s, bad, 5, 3)


def test_macd_fast_must_be_below_slow():
    for f, s_ in ((5, 5), (9, 3)):
        with pytest.raises(InvalidParameter, match="smaller"):
            macd(S(["1", "2", "3"]), f, s_, 2)


@pytest.mark.parametrize("bad", [-1, float("nan"), float("inf"), True, "2", None])
def test_bad_multiplier(bad):
    with pytest.raises(InvalidParameter):
        bollinger(S(["1", "2", "3"]), 2, bad)


def test_insufficient_history_all_none():
    s = S(["1", "2", "3"])
    assert rsi(s, 3).values == atr(s, 3).values == (None, None, None)
    assert set(bollinger(s, 4).middle.values) == {None}


def all_outputs(s: Series):
    m, b = macd(s), bollinger(s)
    return [rsi(s), atr(s), m.line, m.signal, m.histogram, b.middle, b.upper, b.lower]


def test_alignment_and_immutability():
    s = S(rnd(11, 60))
    for out in all_outputs(s):
        assert len(out) == len(s) and out.open_time_ms == s.open_time_ms
        assert out.available_at_ms == s.available_at_ms and out.source_fingerprint == s.fingerprint
        assert out.timeframe == s.timeframe
        assert all(v is None or math.isfinite(v) for v in out.values)
    with pytest.raises(AttributeError):
        macd(s).line = None  # type: ignore[misc]


# ---------- look-ahead ----------

def hlc_series(vals: list[str], spread: str = "1") -> Series:
    return build_series([candle(i, v, high=str(Decimal(v) + Decimal(spread)), low=str(Decimal(v) - Decimal(spread)))
                         for i, v in enumerate(vals)], NOW)


def test_prefix_invariance_bit_exact():
    vals = rnd(12, 90)
    full = [o.values for o in all_outputs(hlc_series(vals))]
    for k in range(1, 91):
        for got, want in zip((o.values for o in all_outputs(hlc_series(vals[:k]))), full, strict=True):
            assert got == want[:k]


def test_future_poisoning():
    vals = rnd(13, 80)
    base = [o.values for o in all_outputs(hlc_series(vals))]
    for k in (20, 40, 79):
        poisoned = vals[:k] + ["900000" if j % 2 else "5" for j in range(80 - k)]
        for got, want in zip((o.values for o in all_outputs(hlc_series(poisoned))), base, strict=True):
            assert got[:k] == want[:k]


def test_determinism():
    s = hlc_series(rnd(14, 1000, 10, 20))
    assert all_outputs(s) == all_outputs(s) == all_outputs(hlc_series(rnd(14, 1000, 10, 20)))


# ---------- fingerprint ----------

def fp(c) -> str:
    return _fingerprint([c])  # the digest alone: some probes below are deliberately not valid candles


def test_fingerprint_sensitive_to_every_included_field():
    base = candle(0, "10", volume="5").model_copy(update={"trade_count": 3, "provider_close_time_ms": 1})
    changes = [{"open": Decimal("9")}, {"high": Decimal("11")}, {"low": Decimal("9")}, {"close": Decimal("9")},
               {"volume": Decimal("6")}, {"quote_volume": Decimal("1")}, {"trade_count": 4},
               {"provider_close_time_ms": 2}, {"symbol": "ETHUSDT"}, {"open_time_ms": base.open_time_ms + 1},
               {"exchange": Exchange.BYBIT}, {"timeframe": Timeframe.H4}]
    digests = {fp(base)}
    for change in changes:
        digests.add(fp(base.model_copy(update=change)))
    assert len(digests) == len(changes) + 1  # every change gave a new, distinct fingerprint
    assert fp(base.model_copy(update={"quote_volume": Decimal("1.0")})) == fp(base.model_copy(
        update={"quote_volume": Decimal("1")}))  # canonical text: 1.0 and 1 are the same number


def test_fingerprint_distinguishes_none_from_zero():
    base = candle(0)
    for field, zero in (("quote_volume", Decimal("0")), ("trade_count", 0), ("provider_close_time_ms", 0)):
        assert fp(base.model_copy(update={field: None})) != fp(base.model_copy(update={field: zero}))


def test_fingerprint_ignores_retrieval_metadata_only():
    base = candle(0)
    other = base.model_copy(update={"source": "elsewhere", "fetched_at": datetime(2030, 1, 1, tzinfo=UTC)})
    assert fp(other) == fp(base)
    assert build_series([other], NOW).fingerprint == build_series([base], NOW).fingerprint
