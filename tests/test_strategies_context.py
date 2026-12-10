"""M4.2: MarketContext and its point-in-time guarantees."""
import dataclasses
import random

import pytest

from tests.test_analytics_mtf import BASE, D1, FAR, H1, HOUR0, M5, W1, WEEK0, make, ramp
from tradeplat.analytics.indicators.moving_average import sma
from tradeplat.analytics.mtf import AlignReason
from tradeplat.analytics.series import Series
from tradeplat.analytics.structure import Trend, find_pivots, trend
from tradeplat.analytics.volatility import Regime as VolRegime
from tradeplat.analytics.volatility import volatility_regime
from tradeplat.market_data.models import Exchange
from tradeplat.strategies.context import EventStream, MarketContext, TimeframeInputs, build_context
from tradeplat.strategies.errors import InvalidContext

DAY0 = D1.floor(BASE)


def walk(seed: int, n: int) -> list[float]:
    r = random.Random(seed)  # noqa: S311
    v, out = 100.0, []
    for _ in range(n):
        v = max(10.0, v + r.uniform(-4, 4))
        out.append(round(v, 3))
    return out


def inputs(series: Series, period: int = 3, events: bool = True) -> TimeframeInputs:
    streams = (EventStream("pivots", series.timeframe, series.fingerprint,
                           find_pivots(series, 1, 1)),) if events else ()
    return TimeframeInputs(series, (sma(series, period),), trend(series, 1, 1), volatility_regime(series, 3, 4),
                           streams)


def strip(obs):
    return tuple(dataclasses.replace(o, source_fingerprint="") for o in obs)


def ctx_at(lower_closes, higher_closes, *, settle=2000, as_of=None, low_tf=M5, high_tf=H1, low_start=HOUR0,
           high_start=HOUR0, period=3):
    lower = make(low_tf, low_start, lower_closes, settle)
    higher = None if higher_closes is None else make(high_tf, high_start, higher_closes, settle)
    return build_context(inputs(lower, period), None if higher is None else inputs(higher, period),
                         as_of_ms=lower.available_at_ms[-1] if as_of is None else as_of), lower, higher


# ---------- valid contexts ----------

def test_lower_only_context():
    lower = make(M5, HOUR0, walk(1, 40))
    c = build_context(inputs(lower), as_of_ms=lower.available_at_ms[-1])
    assert c.decision_candle_open_ms == lower.open_time_ms[-1] and c.decision_time_ms == lower.available_at_ms[-1]
    assert (c.exchange, c.symbol, c.timeframe, c.higher) == ("binance", "BTCUSDT", M5, None)
    assert c.source_fingerprints == ((M5.value, lower.fingerprint),)
    o = c.indicator("sma_3", M5)
    assert o.reason is AlignReason.OK and o.value == sma(lower, 3).values[-1] and o.timeframe == M5
    assert o.source_candle_open_ms == lower.open_time_ms[-1] and o.available_at_ms == c.decision_time_ms
    assert c.trend(M5).value is not None and c.regime(M5).source_fingerprint == lower.fingerprint
    assert isinstance(c, MarketContext)


def test_higher_timeframe_values_come_from_the_expected_closed_candle():
    c, lower, higher = ctx_at(walk(2, 12 * 8), walk(3, 8))
    assert higher is not None
    expected_open = H1.floor(c.decision_time_ms - H1.duration_ms - lower.settle_ms)
    o = c.indicator("sma_3", H1)
    k = higher.open_time_ms.index(expected_open)
    assert o.source_candle_open_ms == expected_open and o.value == sma(higher, 3).values[k]
    assert o.available_at_ms == higher.available_at_ms[k] <= c.decision_time_ms
    assert c.trend(H1).source_candle_open_ms == expected_open and c.regime(H1).source_candle_open_ms == expected_open
    assert dict(c.source_fingerprints) == {M5.value: lower.fingerprint, H1.value: higher.fingerprint}


def test_warmup_is_explicit_never_filled():
    c, _, _ = ctx_at(walk(4, 20), walk(5, 5), period=50)
    for tf in (M5, H1):
        o = c.indicator("sma_50", tf)
        assert o.value is None and o.reason is AlignReason.WARMUP
    c2, _, _ = ctx_at(walk(4, 6), walk(5, 5))  # too short for the volatility regime baseline
    assert c2.regime(M5).value is None and c2.regime(M5).reason is AlignReason.WARMUP


def test_missing_higher_candle_is_not_replaced_by_an_older_one():
    lower = make(M5, HOUR0, walk(6, 12 * 6))
    late = make(H1, HOUR0 + 7 * H1.duration_ms, walk(7, 5))  # the higher series starts after what is needed
    c = build_context(inputs(lower), inputs(late), as_of_ms=lower.available_at_ms[-1])
    o = c.indicator("sma_3", H1)
    assert o.reason is AlignReason.MISSING_HTF and o.value is None and o.source_candle_open_ms is None
    assert c.trend(H1).reason is AlignReason.MISSING_HTF
    early = make(H1, HOUR0, walk(8, 2))  # the higher series ends too early
    c2 = build_context(inputs(lower), inputs(early), as_of_ms=lower.available_at_ms[-1])
    assert c2.indicator("sma_3", H1).reason is AlignReason.MISSING_HTF
    near_epoch = make(M5, 0, walk(9, 6))
    c3 = build_context(inputs(near_epoch), inputs(make(H1, 0, walk(9, 3))), as_of_ms=near_epoch.available_at_ms[-1])
    assert c3.indicator("sma_3", H1).reason is AlignReason.NOT_YET_AVAILABLE


# ---------- point-in-time boundaries ----------

def test_confirmation_boundary_equality_is_visible_and_one_ms_earlier_is_not():
    # 36 five-minute candles end exactly when hour candle 2 becomes knowable (close + settle): equality is allowed
    c, lower, higher = ctx_at(walk(10, 36), walk(11, 6))
    assert higher is not None
    assert c.decision_time_ms == higher.available_at_ms[2]
    assert c.indicator("sma_3", H1).source_candle_open_ms == higher.open_time_ms[2]
    # one five-minute candle fewer: hour candle 2 is not knowable yet, so hour candle 1 is the latest
    c2, _, higher2 = ctx_at(walk(10, 35), walk(11, 6))
    assert higher2 is not None and c2.indicator("sma_3", H1).source_candle_open_ms == higher2.open_time_ms[1]


@pytest.mark.parametrize("settle", [0, 2000, 60_000, 600_000])
def test_settle_margins(settle):
    for n in (30, 34, 35, 36, 37, 40):
        c, lower, higher = ctx_at(walk(12, n), walk(13, 6), settle=settle)
        assert higher is not None
        o = c.indicator("sma_3", H1)
        newest_known = [t for t, a in zip(higher.open_time_ms, higher.available_at_ms, strict=True)
                        if a <= c.decision_time_ms]
        if o.source_candle_open_ms is not None:
            assert o.source_candle_open_ms == max(newest_known)
            assert o.available_at_ms is not None and o.available_at_ms <= c.decision_time_ms
        else:
            assert o.reason in (AlignReason.MISSING_HTF, AlignReason.NOT_YET_AVAILABLE)


def test_daily_and_weekly_utc_boundaries():
    lower = make(H1, DAY0, walk(14, 24 * 4))
    higher = make(D1, DAY0, walk(15, 6))
    c = build_context(inputs(lower), inputs(higher), as_of_ms=lower.available_at_ms[-1])
    # day 4 closes with the last hour
    assert c.indicator("sma_3", D1).source_candle_open_ms == DAY0 + 3 * D1.duration_ms
    short = make(H1, DAY0, walk(14, 24 * 4 - 1))
    c2 = build_context(inputs(short), inputs(higher), as_of_ms=short.available_at_ms[-1])
    assert c2.indicator("sma_3", D1).source_candle_open_ms == DAY0 + 2 * D1.duration_ms
    dlow = make(D1, WEEK0, walk(16, 21))
    whigh = make(W1, WEEK0, walk(17, 4))
    c3 = build_context(inputs(dlow), inputs(whigh), as_of_ms=dlow.available_at_ms[-1])
    assert c3.indicator("sma_3", W1).source_candle_open_ms == WEEK0 + 2 * W1.duration_ms


def test_future_higher_candles_and_events_are_invisible():
    lower_closes, high_closes = walk(18, 12 * 6), walk(19, 12)
    c_full, lower, high_full = ctx_at(lower_closes, high_closes)
    c_cut, _, high_cut = ctx_at(lower_closes, high_closes[:6])  # the same history without later hours
    assert high_full is not None and high_cut is not None and len(high_full) > len(high_cut)
    for kind in ("indicators", "trends", "regimes"):
        assert strip(getattr(c_full, kind)) == strip(getattr(c_cut, kind)), kind
    full_view = c_full.events_of("pivots", H1)
    cut_view = c_cut.events_of("pivots", H1)
    assert full_view.events == cut_view.events
    assert all(p.confirmed_at_ms <= c_full.decision_time_ms for p in full_view.events)
    assert any(p.confirmed_at_ms > c_full.decision_time_ms for p in find_pivots(high_full, 1, 1))  # later ones exist
    assert c_full.source_fingerprints != c_cut.source_fingerprints  # but the dataset provenance still differs


def test_future_poisoning_of_the_higher_series():
    lower_closes, high_closes = walk(20, 12 * 6), walk(21, 12)
    base, _, _ = ctx_at(lower_closes, high_closes)
    poisoned = high_closes[:6] + [1e9 if i % 2 else 0.5 for i in range(6)]
    other, _, _ = ctx_at(lower_closes, poisoned)
    for kind in ("indicators", "trends", "regimes"):
        assert strip(getattr(base, kind)) == strip(getattr(other, kind)), kind
    assert base.events_of("pivots", H1).events == other.events_of("pivots", H1).events


def test_changing_as_of_cannot_add_information_to_the_same_decision():
    lower_closes, high_closes = walk(22, 12 * 6), walk(23, 12)
    base, lower, _ = ctx_at(lower_closes, high_closes)
    for delta in (0, 1, 3_600_000, 90 * 86_400_000):
        later = build_context(inputs(lower), inputs(make(H1, HOUR0, high_closes)),
                              as_of_ms=base.decision_time_ms + delta)
        assert later.decision_time_ms == base.decision_time_ms
        assert later.decision_candle_open_ms == base.decision_candle_open_ms
        assert dataclasses.replace(later, as_of_ms=base.as_of_ms) == base
    with pytest.raises(InvalidContext, match="not yet available"):
        build_context(inputs(lower), as_of_ms=base.decision_time_ms - 1)


def test_prefix_invariance_of_the_decision():
    lower_closes, high_closes = walk(24, 12 * 7), walk(25, 9)
    higher = make(H1, HOUR0, high_closes)
    full_sma = sma(make(M5, HOUR0, lower_closes), 3).values
    for k in range(12, len(lower_closes) + 1, 3):
        prefix = make(M5, HOUR0, lower_closes[:k])
        a = build_context(inputs(prefix), inputs(higher), as_of_ms=prefix.available_at_ms[-1])
        known = sum(1 for t in higher.available_at_ms if t <= a.decision_time_ms)
        b = build_context(inputs(prefix), inputs(make(H1, HOUR0, high_closes[:known])), as_of_ms=FAR)
        for kind in ("indicators", "trends", "regimes"):
            assert strip(getattr(a, kind)) == strip(getattr(b, kind)), (k, kind)
        assert a.events_of("pivots", H1).events == b.events_of("pivots", H1).events
        assert a.indicator("sma_3", M5).value == full_sma[k - 1]  # bit-exact: later lower candles never matter
        assert a.decision_time_ms == prefix.available_at_ms[-1]


def test_repeated_evaluation_is_deterministic_and_immutable():
    one, _, _ = ctx_at(walk(26, 12 * 5), walk(27, 8))
    two, _, _ = ctx_at(walk(26, 12 * 5), walk(27, 8))
    assert one == two
    with pytest.raises(dataclasses.FrozenInstanceError):
        one.symbol = "ETHUSDT"  # type: ignore[misc]
    assert isinstance(one.indicators, tuple) and isinstance(one.events, tuple)
    assert isinstance(one.events[0].events, tuple)


# ---------- rejections ----------

def test_rejections():
    lower = make(M5, HOUR0, walk(28, 40))
    higher = make(H1, HOUR0, walk(29, 6))
    ok_low, ok_high = inputs(lower), inputs(higher)
    T = lower.available_at_ms[-1]
    with pytest.raises(InvalidContext):
        build_context(ok_low, as_of_ms=True)  # type: ignore[arg-type]
    with pytest.raises(InvalidContext):
        build_context(ok_low, as_of_ms=-1)
    with pytest.raises(TypeError):
        build_context(ok_low)  # type: ignore[call-arg]  # as_of_ms is mandatory and explicit
    with pytest.raises(InvalidContext, match="exchange"):
        build_context(ok_low, inputs(make(H1, HOUR0, walk(29, 6), symbol="ETHUSDT")), as_of_ms=T)
    with pytest.raises(InvalidContext, match="exchange"):
        build_context(ok_low, inputs(make(H1, HOUR0, walk(29, 6), exchange=Exchange.BYBIT)), as_of_ms=T)
    with pytest.raises(InvalidContext, match="settle"):
        build_context(ok_low, inputs(make(H1, HOUR0, walk(29, 6), settle=0)), as_of_ms=T)
    with pytest.raises(InvalidContext, match="strictly longer"):
        build_context(ok_high, ok_low, as_of_ms=FAR)  # the "higher" timeframe is shorter
    with pytest.raises(InvalidContext, match="strictly longer"):
        build_context(ok_low, inputs(make(M5, HOUR0, walk(29, 6))), as_of_ms=T)
    other = make(M5, HOUR0, walk(30, 40))  # same shape, different data: another fingerprint
    for bad in (dataclasses.replace(ok_low, indicators=(sma(other, 3),)),
                dataclasses.replace(ok_low, trend=trend(other, 1, 1)),
                dataclasses.replace(ok_low, regime=volatility_regime(other, 3, 4)),
                dataclasses.replace(ok_low, event_streams=(EventStream("pivots", M5, other.fingerprint, ()),))):
        with pytest.raises(InvalidContext, match="not computed"):
            build_context(bad, as_of_ms=T)
    other_high = make(H1, HOUR0, walk(31, 6))
    for bad_high in (dataclasses.replace(ok_high, indicators=(sma(other_high, 3),)),
                     dataclasses.replace(ok_high, trend=trend(other_high, 1, 1)),
                     dataclasses.replace(ok_high, regime=volatility_regime(other_high, 3, 4))):
        with pytest.raises(InvalidContext):
            build_context(ok_low, bad_high, as_of_ms=T)
    with pytest.raises(InvalidContext, match="duplicate"):
        build_context(dataclasses.replace(ok_low, indicators=(sma(lower, 3), sma(lower, 3))), as_of_ms=T)


def test_unsorted_or_duplicated_event_streams_are_refused():
    lower = make(M5, HOUR0, walk(32, 60))
    pivots = find_pivots(lower, 1, 1)
    assert len(pivots) > 3
    for events in (tuple(reversed(pivots)), pivots + pivots[:1]):
        stream = EventStream("pivots", M5, lower.fingerprint, events)
        with pytest.raises(InvalidContext):
            build_context(TimeframeInputs(lower, event_streams=(stream,)), as_of_ms=lower.available_at_ms[-1])
    with pytest.raises(InvalidContext):
        build_context(TimeframeInputs(lower, event_streams=(EventStream("p", M5, lower.fingerprint, list(pivots)),)),  # type: ignore[arg-type]
                      as_of_ms=lower.available_at_ms[-1])
    ok = EventStream("pivots", M5, lower.fingerprint, pivots)
    c = build_context(TimeframeInputs(lower, event_streams=(ok,)), as_of_ms=lower.available_at_ms[-1])
    assert c.events_of("pivots", M5).events == pivots
    with pytest.raises(InvalidContext):
        c.events_of("nope", M5)
    with pytest.raises(InvalidContext):
        c.indicator("sma_3", M5)  # never supplied
    assert Trend.UP is not None and VolRegime.NORMAL is not None and ramp(1) == [10.0]
