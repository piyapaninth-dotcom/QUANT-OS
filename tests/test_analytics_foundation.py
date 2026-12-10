"""M3.2: analytics boundary (series.py), SMA and EMA. References are exact Fractions or hand-checked numbers."""
import random
import re
from datetime import UTC, datetime
from decimal import Decimal
from fractions import Fraction
from pathlib import Path

import pytest

from tradeplat.analytics.errors import GapInSeries, InvalidParameter, InvalidSeries, MissingTrustedTime
from tradeplat.analytics.indicators.moving_average import ema, sma
from tradeplat.analytics.series import _to_float, build_series, contiguous_tail
from tradeplat.core.timeframes import Timeframe
from tradeplat.market_data.models import Candle, Exchange

H = Timeframe.H1.duration_ms
T0 = 1_700_000_000_000 // H * H
SETTLE = 2_000
NOW = T0 + 2000 * H  # far after every test candle


def candle(i: int, close: str = "10", *, high: str | None = None, low: str | None = None, volume: str = "5",
           tf: Timeframe = Timeframe.H1, symbol: str = "BTCUSDT", exchange: Exchange = Exchange.BINANCE,
           open_time_ms: int | None = None) -> Candle:
    c = Decimal(close)
    return Candle(exchange=exchange, symbol=symbol, timeframe=tf,
                  open_time_ms=T0 + i * tf.duration_ms if open_time_ms is None else open_time_ms,
                  open=c, high=Decimal(high) if high else c, low=Decimal(low) if low else c, close=c,
                  volume=Decimal(volume), source="test", fetched_at=datetime(2026, 1, 1, tzinfo=UTC))


def closes(values: list[str]) -> list[Candle]:
    return [candle(i, v) for i, v in enumerate(values)]


def series_of(values: list[str]):
    return build_series(closes(values), NOW)


# ---------- boundary ----------

def test_valid_conversion_and_metadata():
    s = build_series([candle(0, "1.5", volume="2.25"), candle(1, "2.5")], NOW)
    assert (s.close, s.volume[0], len(s)) == ((1.5, 2.5), 2.25, 2)
    assert s.open_time_ms == (T0, T0 + H)
    assert s.available_at_ms == (T0 + H + SETTLE, T0 + 2 * H + SETTLE)
    assert (s.exchange, s.symbol, s.timeframe) == (Exchange.BINANCE, "BTCUSDT", Timeframe.H1)


def test_empty_is_rejected():
    with pytest.raises(InvalidSeries, match="empty"):
        build_series([], NOW)


@pytest.mark.parametrize("bad", [None, True, -1, 1.5, "1"])
def test_missing_or_bad_trusted_time(bad):
    with pytest.raises(MissingTrustedTime):
        build_series(closes(["1"]), bad)  # type: ignore[arg-type]


def test_bad_settle():
    with pytest.raises(InvalidSeries):
        build_series(closes(["1"]), NOW, settle_ms=-1)


def test_invalid_ohlcv():
    with pytest.raises(InvalidSeries, match="invalid"):
        build_series([candle(0, "5", high="4")], NOW)  # high below close/low
    with pytest.raises(InvalidSeries, match="invalid"):
        build_series([candle(0, "5", volume="-1")], NOW)


def test_duplicate_unsorted_misaligned():
    with pytest.raises(InvalidSeries, match="duplicate"):
        build_series([candle(0), candle(0)], NOW)
    with pytest.raises(InvalidSeries, match="order"):
        build_series([candle(1), candle(0)], NOW)
    with pytest.raises(InvalidSeries, match="grid"):
        build_series([candle(0, open_time_ms=T0 + 1)], NOW)


def test_mixed_identity():
    for other in (candle(1, symbol="ETHUSDT"), candle(1, exchange=Exchange.BYBIT)):
        with pytest.raises(InvalidSeries, match="mix"):
            build_series([candle(0), other], NOW)
    with pytest.raises(InvalidSeries, match="mix"):
        build_series([candle(0), candle(0, tf=Timeframe.H4, open_time_ms=T0 + 4 * H)], NOW)


def test_forming_and_future_candles_are_rejected_not_dropped():
    last_close = T0 + H + SETTLE
    build_series([candle(0)], last_close)  # exactly closed: accepted
    with pytest.raises(InvalidSeries, match="FORMING"):
        build_series([candle(0)], last_close - 1)
    with pytest.raises(InvalidSeries, match="FUTURE"):
        build_series([candle(5)], T0)


def test_gaps_rejected_by_default_and_reported_by_tail():
    cs = [candle(0), candle(1), candle(3), candle(4), candle(6), candle(7), candle(8)]
    with pytest.raises(GapInSeries) as err:
        build_series(cs, NOW)
    assert err.value.gaps == ((T0 + H, T0 + 3 * H), (T0 + 4 * H, T0 + 6 * H))
    tail = contiguous_tail(cs, NOW)
    assert tail.discarded_count == 4 and len(tail.series) == 3
    assert tail.series.open_time_ms[0] == T0 + 6 * H and tail.gaps == err.value.gaps
    clean = contiguous_tail([candle(0), candle(1)], NOW)
    assert (clean.discarded_count, clean.gaps, len(clean.series)) == (0, (), 2)


def test_contiguous_tail_is_as_strict_as_build_series():
    with pytest.raises(InvalidSeries):
        contiguous_tail([candle(1), candle(0)], NOW)
    with pytest.raises(MissingTrustedTime):
        contiguous_tail([candle(0)], None)


def test_float_overflow_rejected():
    huge = Decimal("1e400")  # valid Decimal, not a finite float
    c = Candle.model_construct(**{**candle(0).model_dump(), "open": huge, "high": huge, "low": huge, "close": huge})
    with pytest.raises(InvalidSeries, match="VALUE_OUT_OF_RANGE"):  # the shared validator stops it first
        build_series([c], NOW)
    with pytest.raises(InvalidSeries, match="finite"):  # and the float conversion is a second guard
        _to_float(huge)


def test_fingerprint_stable_and_sensitive():
    a, b = series_of(["1", "2", "3"]), series_of(["1", "2", "3"])
    assert a.fingerprint == b.fingerprint and re.fullmatch(r"[0-9a-f]{64}", a.fingerprint)
    assert series_of(["1", "2", "3.0"]).fingerprint == a.fingerprint  # canonical text: 3 == 3.0
    assert series_of(["1", "2", "4"]).fingerprint != a.fingerprint  # a corrected candle changes it
    # incidental metadata is excluded
    other = [candle(i, v).model_copy(update={"source": "x"}) for i, v in enumerate(["1", "2", "3"])]
    assert build_series(other, NOW).fingerprint == a.fingerprint
    # as_of_ms does not change the data identity
    assert build_series(closes(["1", "2", "3"]), NOW + 5 * H).fingerprint == a.fingerprint


def test_series_is_immutable():
    s = series_of(["1"])
    with pytest.raises(AttributeError):
        s.symbol = "X"  # type: ignore[misc]


# ---------- SMA ----------

def test_sma_known_values():
    out = sma(series_of([str(i) for i in range(1, 11)]), 3)
    assert out.values == (None, None, 2.0, 3.0, 4.0, 5.0, 6.0, 7.0, 8.0, 9.0)
    assert out.name == "sma" and out.period == 3 and len(out) == 10


def test_indicator_alignment_metadata():
    s = series_of(["1", "2", "3", "4"])
    out = sma(s, 2)
    assert out.open_time_ms == s.open_time_ms and out.available_at_ms == s.available_at_ms
    assert out.source_fingerprint == s.fingerprint and out.timeframe == s.timeframe


def test_period_one_is_identity():
    vals = ["3.5", "1.25", "9"]
    assert sma(series_of(vals), 1).values == (3.5, 1.25, 9.0)
    assert ema(series_of(vals), 1).values == (3.5, 1.25, 9.0)  # alpha = 1


@pytest.mark.parametrize("fn", [sma, ema])
@pytest.mark.parametrize("bad", [0, -3, 2.0, True, None, "3"])
def test_bad_period(fn, bad):
    with pytest.raises(InvalidParameter):
        fn(series_of(["1", "2"]), bad)


@pytest.mark.parametrize("fn", [sma, ema])
def test_insufficient_history_all_none(fn):
    assert fn(series_of(["1", "2"]), 3).values == (None, None)


@pytest.mark.parametrize("fn", [sma, ema])
def test_constant_series(fn):
    out = fn(series_of(["7.25"] * 12), 5)
    assert out.values[:4] == (None,) * 4 and all(v == 7.25 for v in out.values[4:])


# ---------- EMA ----------

def _ema_reference(vals: list[str], n: int) -> list[Fraction | None]:
    """Independent exact-arithmetic EMA: separate code path from the implementation (Fractions, no floats)."""
    xs = [Fraction(v) for v in vals]
    alpha = Fraction(2, n + 1)
    out: list[Fraction | None] = [None] * len(xs)
    if len(xs) < n:
        return out
    prev = sum(xs[:n], Fraction(0)) / n
    out[n - 1] = prev
    for i in range(n, len(xs)):
        prev = alpha * xs[i] + (1 - alpha) * prev
        out[i] = prev
    return out


def test_ema_hand_checked():
    # n=3: seed = (1+2+3)/3 = 2 at index 2; alpha = 0.5; then 0.5*4 + 0.5*2 = 3; 0.5*5 + 0.5*3 = 4
    assert ema(series_of(["1", "2", "3", "4", "5"]), 3).values == (None, None, 2.0, 3.0, 4.0)


def test_ema_matches_exact_reference():
    rng = random.Random(7)  # noqa: S311
    vals = [f"{rng.uniform(100, 200):.4f}" for _ in range(300)]
    for n in (2, 5, 12, 26):
        got = ema(series_of(vals), n).values
        want = _ema_reference(vals, n)
        for g, w in zip(got, want, strict=True):
            if w is None:
                assert g is None
            else:
                assert g is not None and abs(g - float(w)) <= 1e-9 * max(1.0, abs(float(w)))


def test_sma_matches_exact_reference():
    rng = random.Random(11)  # noqa: S311
    vals = [f"{rng.uniform(0, 1000):.6f}" for _ in range(200)]
    got = sma(series_of(vals), 20).values
    for i, g in enumerate(got):
        if i < 19:
            assert g is None
        else:
            want = sum((Fraction(v) for v in vals[i - 19:i + 1]), Fraction(0)) / 20
            assert g is not None and abs(g - float(want)) <= 1e-9 * max(1.0, abs(float(want)))


# ---------- look-ahead ----------

INDICATORS = [("sma", lambda s: sma(s, 5)), ("ema", lambda s: ema(s, 5)), ("ema12", lambda s: ema(s, 12))]


def _random_vals(seed: int, n: int) -> list[str]:
    rng = random.Random(seed)  # noqa: S311
    return [f"{rng.uniform(1, 500):.5f}" for _ in range(n)]


@pytest.mark.parametrize(("name", "fn"), INDICATORS)
def test_prefix_invariance_bit_exact(name, fn):
    vals = _random_vals(3, 120)
    full = fn(series_of(vals)).values
    for k in range(1, 121):
        assert fn(series_of(vals[:k])).values == full[:k], f"{name} changed at prefix {k}"


@pytest.mark.parametrize(("name", "fn"), INDICATORS)
def test_future_poisoning(name, fn):
    vals = _random_vals(5, 80)
    base = fn(series_of(vals)).values
    for k in (10, 30, 79):
        poisoned = vals[:k] + ["1e12" if j % 2 else "0.00000001" for j in range(80 - k)]
        assert fn(series_of(poisoned)).values[:k] == base[:k]


@pytest.mark.parametrize(("name", "fn"), INDICATORS)
def test_determinism(name, fn):
    vals = _random_vals(9, 1000)
    runs = [fn(series_of(vals)) for _ in range(3)]
    assert runs[0] == runs[1] == runs[2]


# ---------- purity ----------

def test_analytics_package_imports_no_io_or_clock():
    forbidden = re.compile(
        r"^\s*(?:import|from)\s+(sqlalchemy|httpx|socket|requests|urllib|time|asyncio|alembic)\b", re.M)
    clock = re.compile(r"datetime\.(?:now|utcnow)|utcnow\(|time\.time|trusted_now|monotonic")
    root = Path(__file__).resolve().parent.parent / "tradeplat" / "analytics"
    files = list(root.rglob("*.py"))
    assert len(files) >= 5
    for f in files:
        text = f.read_text(encoding="utf-8")
        assert not forbidden.search(text), f"{f} imports an I/O module"
        assert not clock.search(text), f"{f} reads a clock"
        for m in re.finditer(r"^\s*(?:from|import)\s+tradeplat\.(\S+)", text, re.M):
            banned = ("database", "api", "trading", "market_data.providers")
            assert not m.group(1).startswith(banned), f"{f}: {m.group(0)}"
