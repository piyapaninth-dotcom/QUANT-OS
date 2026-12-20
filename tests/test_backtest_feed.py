"""M6-S2 tests. FIXTURES ARE HAND-WRITTEN AND SYNTHETIC: not market data, no performance meaning."""
import gc
from datetime import UTC, datetime, timedelta, timezone
from decimal import ROUND_DOWN, localcontext

import pytest

from tests.test_backtest_dataset import T0, H, bar, build
from tradeplat.backtest.clock import ClockError, HistoricalClock
from tradeplat.backtest.dataset import DatasetSnapshot
from tradeplat.backtest.feed import FeedError, HistoricalFeed, LookAheadError, View


def two_symbols() -> DatasetSnapshot:
    return build([bar(i, s) for i in range(3) for s in ("ETHUSDT", "BTCUSDT")])


def run(ds: DatasetSnapshot) -> list[View]:
    feed, out = HistoricalFeed(ds, HistoricalClock(T0)), []
    while (v := feed.advance()) is not None:
        out.append(v)
    return out


def test_batches_are_published_whole_in_symbol_order_and_clock_follows():
    clock = HistoricalClock(T0)
    feed = HistoricalFeed(two_symbols(), clock)
    v = feed.advance()
    assert v is not None and v.now == T0 + H == clock.now and v.batches_seen == 1
    assert [b.symbol for b in v.last_batch] == ["BTCUSDT", "ETHUSDT"]  # both symbols, together
    assert v.latest("BTCUSDT") is not None and v.latest("ETHUSDT") is not None
    assert all(b.close_time <= v.now for s in ("BTCUSDT", "ETHUSDT") for b in v.history(s))


def test_future_access_is_refused():
    v = HistoricalFeed(two_symbols(), HistoricalClock(T0)).advance()
    assert v is not None
    assert len(v.history("BTCUSDT")) == 1 and v.at("BTCUSDT", 0).symbol == "BTCUSDT"
    for i in (1, 2, 99, -1):
        with pytest.raises(LookAheadError):
            v.at("BTCUSDT", i)
    assert v.history("NOPEUSDT") == () and v.latest("NOPEUSDT") is None
    with pytest.raises(AttributeError):
        v.history("BTCUSDT").append(None)  # type: ignore[attr-defined]
    with pytest.raises(TypeError):
        v._hist["BTCUSDT"] = ()  # type: ignore[index]
    with pytest.raises(AttributeError):
        v.now = T0  # type: ignore[misc]


def test_an_old_view_never_shows_later_bars():
    feed = HistoricalFeed(two_symbols(), HistoricalClock(T0))
    first = feed.advance()
    assert first is not None
    feed.advance(), feed.advance()
    assert len(first.history("BTCUSDT")) == 1 and first.now == T0 + H


def test_no_path_from_a_view_to_the_dataset():
    ds = two_symbols()
    forbidden = {id(ds), id(ds._batches), *(id(b) for b in ds._batches)}
    feed = HistoricalFeed(ds, HistoricalClock(T0))
    v = feed.advance()
    assert v is not None
    seen: dict[int, object] = {}
    stack: list[object] = [v]
    while stack:
        o = stack.pop()
        if id(o) in seen:
            continue
        seen[id(o)] = o
        assert id(o) not in forbidden
        assert not isinstance(o, (DatasetSnapshot, HistoricalFeed, HistoricalClock))
        stack.extend(gc.get_referents(o))


def test_no_rewind_replay_or_double_consumption():
    feed = HistoricalFeed(two_symbols(), HistoricalClock(T0))
    nows = []
    while (v := feed.advance()) is not None:
        nows.append(v.now)
    assert nows == [T0 + H, T0 + 2 * H, T0 + 3 * H]
    assert feed.advance() is None and feed.advance() is None  # finished stays finished
    assert not hasattr(feed, "rewind") and not hasattr(feed, "reset")


def test_clock_must_not_be_ahead_and_the_feed_then_fails_closed():
    clock = HistoricalClock(T0 + 5 * H)
    feed = HistoricalFeed(two_symbols(), clock)
    with pytest.raises(ClockError):
        feed.advance()
    with pytest.raises(FeedError, match="failed closed"):
        feed.advance()  # a failure never skips ahead


def test_gap_policy():
    gapped = build([bar(0), bar(1), bar(3)], allow_gaps=True)
    with pytest.raises(FeedError, match="1 missing-bar gap"):
        HistoricalFeed(gapped, HistoricalClock(T0))
    feed = HistoricalFeed(gapped, HistoricalClock(T0), research_gaps=True)
    assert feed.complete is False
    views = []
    while (v := feed.advance()) is not None:
        views.append(v)
    assert [len(v.gaps) for v in views] == [0, 0, 1]  # revealed only by the bar that follows the hole
    assert all(v.complete is False for v in views)
    assert len(views[-1].history("BTCUSDT")) == 3  # nothing invented
    assert HistoricalFeed(two_symbols(), HistoricalClock(T0)).complete is True


def test_execution_boundary():
    v = HistoricalFeed(two_symbols(), HistoricalClock(T0)).advance()
    assert v is not None
    assert v.can_execute_on(T0 + H)  # the next bar opens exactly when this one closed
    assert not v.can_execute_on(T0)  # the bar just observed opened earlier
    assert not v.can_execute_on(T0 + H - timedelta(seconds=1))
    assert v.can_execute_on((T0 + H).astimezone(timezone(timedelta(hours=7))))
    with pytest.raises(ClockError):
        v.can_execute_on(datetime(2026, 1, 1, 1))


def test_utc_normalisation_and_deterministic_sequences():
    plus7 = timezone(timedelta(hours=7))
    ds = two_symbols()
    clock = HistoricalClock(T0.astimezone(plus7))
    feed = HistoricalFeed(ds, clock)
    first = feed.advance()
    assert first is not None and first.now.utcoffset() == timedelta(0)
    a, b = run(ds), run(ds)
    assert [(v.now, v.last_batch) for v in a] == [(v.now, v.last_batch) for v in b]


def test_context_independence_and_no_caller_state_change():
    ds = two_symbols()
    fp, n = ds.fingerprint, len(ds)
    ref = [(v.now, v.last_batch) for v in run(ds)]
    with localcontext() as c:
        c.prec, c.rounding = 3, ROUND_DOWN
        assert [(v.now, v.last_batch) for v in run(ds)] == ref
    assert ds.fingerprint == fp and len(ds) == n and [len(x) for x in ds.batches()] == [2, 2, 2]
    assert HistoricalClock(T0).now == T0 and datetime(2026, 1, 1, tzinfo=UTC) == T0


def test_a_malformed_batch_kills_the_feed():
    good = two_symbols()
    eth, btc = good._batches[0][1], good._batches[0][0]
    later = good._batches[1][0]
    for bad in ((eth, btc), (btc, later)):  # unsorted symbols; mixed close times
        ds = DatasetSnapshot(good.manifest, good.fingerprint, (), (bad,))
        feed = HistoricalFeed(ds, HistoricalClock(T0))
        with pytest.raises(FeedError, match="malformed"):
            feed.advance()
        with pytest.raises(FeedError, match="failed closed"):
            feed.advance()
