"""The offline multi-series ingestion pass (M2-C1). Every exchange is a fake reply function: no network is reachable.

Tests using `db` run on the SQLite stand-in for the lease guard (logic only) and on real PostgreSQL in CI.
"""
import pytest
from sqlalchemy import func, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from tests import test_lease, test_sync_writers
from tests.binance_helpers import kline_row, ok, status
from tests.test_ingestion_cycle import Clock, take_over
from tests.test_lease import take
from tradeplat.core.timeframes import MONDAY_ANCHOR_MS, Timeframe
from tradeplat.db import CandleRow, SyncStateRow
from tradeplat.market_data import ingestion_plan as plan_mod
from tradeplat.market_data.closure import ClosureState, closure_state
from tradeplat.market_data.ingestion_plan import (
    ALLOWED_SYMBOLS,
    DEFAULT_PLAN,
    WINDOW_SLOTS,
    InvalidPlan,
    PlanStatus,
    SeriesStatus,
    run_ingestion_plan,
    validate_plan,
)
from tradeplat.market_data.lease import CommitOutcomeUnknown, LeaseLost
from tradeplat.market_data.models import Exchange
from tradeplat.market_data.providers.binance.intervals import from_binance

WEEK = Timeframe.W1.duration_ms
BASE = MONDAY_ANCHOR_MS + 2_800 * WEEK  # a Monday, so it is on every grid
S = BASE + 30_000  # the exchange and local time
TIME, KLINES = "/api/v3/time", "/api/v3/klines"

db = test_sync_writers.db
engine, quick = test_lease.engine, test_lease.quick
sqlite_engine, stand_in = test_lease.sqlite_engine, test_lease.stand_in

BTC = "BTCUSDT"
ETH = "ETHUSDT"


def s_(symbol, tf):
    return (Exchange.BINANCE, symbol, tf)


class Fake:
    """A fake Binance serving every grid slot of the requested range. `replies` overrides one (symbol, interval)."""

    def __init__(self, *, server=S, replies=None, time_reply=None):
        self.server, self.replies, self.time_reply = server, replies or {}, time_reply
        self.requests, self.on_klines = [], None

    def __call__(self, request):
        self.requests.append(request)
        if request.url.path == TIME:
            return self.time_reply or ok({"serverTime": self.server})
        assert request.url.path == KLINES, request.url.path
        q = request.url.params
        key = (q["symbol"], q["interval"])
        if self.on_klines:
            self.on_klines(len(self.klines))
        reply = self.replies.get(key)
        if isinstance(reply, Exception):
            raise reply
        tf = from_binance(q["interval"])
        opens = range(int(q["startTime"]), int(q["endTime"]) + 1, tf.duration_ms)
        rows = [kline_row(t, tf) for t in list(opens)[:int(q["limit"])]]
        if callable(reply):
            return ok(reply(rows, tf))
        return reply if reply is not None else ok(rows)

    @property
    def klines(self):
        return [dict(r.url.params) for r in self.requests if r.url.path == KLINES]


def run(db_, fake=None, lease=None, clock=None, plan=DEFAULT_PLAN, **kwargs):
    fake = fake or Fake()  # a callable object, which the pass refuses: forward through a function
    return run_ingestion_plan(db_, lease or take(db_), lambda request: fake(request), plan,
                              local_ms=clock or Clock(S), **kwargs)


def per_series(db_):
    with Session(db_) as s:
        rows = s.execute(select(CandleRow.symbol, CandleRow.timeframe, func.count()).group_by(
            CandleRow.symbol, CandleRow.timeframe)).all()
    return {(sym, tf): n for sym, tf, n in rows}


def failures(db_):
    with Session(db_) as s:
        return {(r.symbol, r.timeframe): r.consecutive_failures for r in s.scalars(select(SyncStateRow))}


# --- the plan ---

def test_the_default_plan_is_btc_and_eth_across_all_eight_timeframes_in_a_fixed_order():
    assert len(DEFAULT_PLAN) == 16 and set(ALLOWED_SYMBOLS) == {BTC, ETH}
    assert DEFAULT_PLAN[0] == s_(BTC, Timeframe.M1) and DEFAULT_PLAN[7] == s_(BTC, Timeframe.W1)
    assert DEFAULT_PLAN[8] == s_(ETH, Timeframe.M1) and DEFAULT_PLAN[-1] == s_(ETH, Timeframe.W1)
    for symbol in (BTC, ETH):
        lengths = [t.duration_ms for _, sym, t in DEFAULT_PLAN if sym == symbol]
        assert lengths == sorted(lengths) and len(set(lengths)) == 8
    assert validate_plan(DEFAULT_PLAN) == DEFAULT_PLAN


@pytest.mark.parametrize("bad", [
    [], (), "BTCUSDT", None, [s_(BTC, Timeframe.M1), s_(BTC, Timeframe.M1)], [(Exchange.BINANCE, BTC)],
    [(Exchange.BINANCE, "DOGEUSDT", Timeframe.M1)], [(Exchange.BINANCE, "btcusdt", Timeframe.M1)],
    [("binance", BTC, Timeframe.M1)], [(Exchange.BINANCE, BTC, "1m")], [(Exchange.BINANCE, BTC, None)], [42],
], ids=["empty list", "empty tuple", "string", "none", "duplicate", "short tuple", "unknown symbol", "lower case",
        "exchange as text", "timeframe as text", "no timeframe", "not a tuple"])
def test_an_invalid_plan_is_refused_before_any_work(bad):
    with pytest.raises(InvalidPlan):
        validate_plan(bad)


@pytest.mark.parametrize("kwargs", [
    {"start_index": -1}, {"start_index": 16}, {"start_index": True}, {"start_index": 1.0}, {"max_series": 0},
    {"max_series": -3}, {"max_series": True}, {"max_series": "4"},
])
def test_a_bad_index_or_batch_size_is_refused_before_any_work(kwargs):
    class Untouchable:
        def __getattr__(self, name):
            pytest.fail("a refused call must not touch the database")

    with pytest.raises(InvalidPlan):
        run_ingestion_plan(Untouchable(), Untouchable(), lambda request: pytest.fail("no request"), DEFAULT_PLAN,
                           local_ms=Clock(S), **kwargs)


def test_only_a_plain_synchronous_function_is_accepted():
    class Callable_:
        def __call__(self, request):
            pytest.fail("refused")

    for bad in (Callable_(), Callable_().__call__, None, 42):
        with pytest.raises(TypeError):
            run_ingestion_plan(None, None, bad, DEFAULT_PLAN, local_ms=Clock(S))  # type: ignore[arg-type]


# --- the full plan, in deterministic batches ---

def test_sixteen_series_are_stored_in_four_bounded_batches_and_a_repeat_changes_nothing(db):
    fake = Fake()
    lease = take(db)
    index, seen = 0, []
    for expected_next in (4, 8, 12, 0):
        before = len(fake.requests)
        out = run(db, fake, lease, start_index=index)
        assert out.status is PlanStatus.COMPLETE and not out.failed and not out.not_attempted
        assert out.batch == DEFAULT_PLAN[index:index + 4] and out.completed == out.batch
        assert len(fake.requests) - before == 1 + 4  # one server time, one klines request per series
        assert out.next_index == expected_next
        seen += out.batch
        index = out.next_index
    assert tuple(seen) == DEFAULT_PLAN
    counts = per_series(db)
    assert len(counts) == 16 and set(counts.values()) == {WINDOW_SLOTS}
    assert failures(db) == {k: 0 for k in failures(db)} and len(failures(db)) == 16

    second = run(db, fake, lease, start_index=0)  # the same candles again
    assert second.status is PlanStatus.COMPLETE
    assert all(r.stored.inserted == 0 and r.stored.already_stored == WINDOW_SLOTS for r in second.reports)
    assert per_series(db) == counts


def test_a_batch_wraps_round_the_end_of_the_plan(db):
    out = run(db, start_index=14, max_series=4)
    assert out.batch == (*DEFAULT_PLAN[14:], *DEFAULT_PLAN[:2]) and out.next_index == 2
    assert out.status is PlanStatus.COMPLETE


def test_a_batch_larger_than_the_plan_is_the_whole_plan_once(db):
    two = (s_(BTC, Timeframe.H1), s_(ETH, Timeframe.H1))
    out = run(db, plan=two, max_series=10)
    assert out.batch == two and out.next_index == 0 and out.status is PlanStatus.COMPLETE


def test_the_order_does_not_depend_on_what_the_exchange_returns(db):
    out = run(db, Fake(replies={(BTC, "1m"): lambda rows, tf: list(reversed(rows))}))
    assert [r.series for r in out.reports] == list(DEFAULT_PLAN[:4])
    assert out.status is PlanStatus.COMPLETE


# --- timeframe handling ---

def test_every_stored_candle_is_on_its_utc_grid_and_weeks_open_on_monday(db):
    run_all(db)
    with Session(db) as s:
        rows = s.execute(select(CandleRow.timeframe, CandleRow.open_time_ms)).all()
    assert len(rows) == 16 * WINDOW_SLOTS
    for tf, open_ms in rows:
        assert Timeframe(tf).is_aligned(open_ms)
        if tf == "1w":
            assert (open_ms - MONDAY_ANCHOR_MS) % WEEK == 0


def run_all(db_, fake=None):
    fake = fake or Fake()
    lease = take(db_)
    outs, index = [], 0
    for _ in range(4):
        outs.append(run(db_, fake, lease, start_index=index))
        index = outs[-1].next_index
    return outs


def test_only_closed_candles_are_requested_and_the_next_one_is_still_forming(db):
    out = run(db, plan=DEFAULT_PLAN, max_series=16)
    assert len(out.reports) == 16
    for r in out.reports:
        tf = r.series[2]
        _, end = r.window
        assert closure_state(end, tf, S) is ClosureState.CLOSED
        assert closure_state(end + tf.duration_ms, tf, S) is not ClosureState.CLOSED
        assert r.window[1] - r.window[0] == (WINDOW_SLOTS - 1) * tf.duration_ms
    with Session(db) as s:
        newest = {(r.symbol, r.timeframe): r.m for r in s.execute(
            select(CandleRow.symbol, CandleRow.timeframe, func.max(CandleRow.open_time_ms).label("m")).group_by(
                CandleRow.symbol, CandleRow.timeframe))}
    assert all(newest[(r.series[1], r.series[2].value)] == r.window[1] for r in out.reports)


def test_a_forming_candle_in_a_reply_is_never_stored(db):
    def with_forming(rows, tf):
        last = int(rows[-1][0])
        return [*rows, kline_row(last + tf.duration_ms, tf)]  # the slot after the newest closed one

    # the adapter refuses a reply outside the requested range, so nothing at all is stored for that series
    out = run(db, Fake(replies={(BTC, "1h"): with_forming}), plan=(s_(BTC, Timeframe.H1),))
    assert out.status is PlanStatus.PARTIAL and out.reports[0].status is SeriesStatus.PROVIDER_FAILED
    assert per_series(db) == {} and failures(db) == {(BTC, "1h"): 1}


def test_duplicate_identical_rows_are_stored_once(db):
    # a page never holds more than the limit, so the copy replaces the first slot's row
    out = run(db, Fake(replies={(BTC, "1h"): lambda rows, tf: [*rows[1:], rows[3]]}), plan=(s_(BTC, Timeframe.H1),))
    assert out.status is PlanStatus.COMPLETE and out.reports[0].status is SeriesStatus.STORED_WITH_MISSING
    assert per_series(db) == {(BTC, "1h"): WINDOW_SLOTS - 1} and out.reports[0].stored.inserted == WINDOW_SLOTS - 1


def test_invalid_candles_only_is_a_recorded_failure_and_does_not_hide_other_series(db):
    bad = Fake(replies={(BTC, "5m"): lambda rows, tf: [kline_row(int(r[0]), tf, h="1") for r in rows]})
    out = run(db, bad)
    by_tf = {r.series[2]: r for r in out.reports}
    assert by_tf[Timeframe.M5].status is SeriesStatus.NO_USABLE_CANDLE and by_tf[Timeframe.M5].failure_recorded
    assert out.status is PlanStatus.PARTIAL and Timeframe.M5 not in [s[2] for s in out.completed]
    assert (BTC, "5m") not in per_series(db) and failures(db)[(BTC, "5m")] == 1
    assert per_series(db)[(BTC, "1m")] == WINDOW_SLOTS


def test_missing_slots_are_reported_with_their_gaps(db):
    def holey(rows, tf):
        return [r for i, r in enumerate(rows) if i not in (10, 11, 500)]

    out = run(db, Fake(replies={(BTC, "1h"): holey}), plan=(s_(BTC, Timeframe.H1),))
    r = out.reports[0]
    assert r.status is SeriesStatus.STORED_WITH_MISSING and r.missing_slots == 3
    assert sorted(g.count for g in r.gaps) == [1, 2] and out.status is PlanStatus.COMPLETE


def test_an_empty_reply_is_no_data_and_a_failure(db):
    out = run(db, Fake(replies={(BTC, "1h"): lambda rows, tf: []}), plan=(s_(BTC, Timeframe.H1),))
    assert out.reports[0].status is SeriesStatus.NO_DATA and out.status is PlanStatus.PARTIAL
    assert failures(db) == {(BTC, "1h"): 1} and per_series(db) == {}


# --- failures: isolated or stopping ---

def test_a_series_failing_on_its_own_is_isolated_and_the_pass_is_not_a_success(db):
    out = run(db, Fake(replies={(BTC, "5m"): status(500)}))
    by_tf = {r.series[2]: r for r in out.reports}
    assert by_tf[Timeframe.M5].status is SeriesStatus.PROVIDER_FAILED and by_tf[Timeframe.M5].failure_recorded
    assert out.status is PlanStatus.PARTIAL and len(out.completed) == 3 and len(out.failed) == 1
    assert out.next_index == 4 and out.not_attempted == ()  # passed over, and the rest still ran
    assert failures(db)[(BTC, "5m")] == 1 and (BTC, "5m") not in per_series(db)
    assert per_series(db)[(BTC, "15m")] == WINDOW_SLOTS


@pytest.mark.parametrize("reply, restriction, retry", [
    (status(429, headers={"Retry-After": "120"}), "RATE_LIMITED", 120),
    (status(418, headers={"Retry-After": "600"}), "BANNED", 600),
    (status(451), "GEO_RESTRICTED", None),
], ids=["429", "418", "451"])
def test_a_provider_restriction_stops_the_pass_and_nothing_after_it_is_requested(db, reply, restriction, retry):
    fake = Fake(replies={(BTC, "5m"): reply})
    out = run(db, fake)
    assert out.status is PlanStatus.PROVIDER_RESTRICTED and out.provider_restriction == restriction
    if retry is not None:
        assert out.retry_after_s == retry
    assert [r.status for r in out.reports] == [
        SeriesStatus.STORED, SeriesStatus.PROVIDER_FAILED, SeriesStatus.NOT_ATTEMPTED, SeriesStatus.NOT_ATTEMPTED]
    assert [k["interval"] for k in fake.klines] == ["1m", "5m"]  # nothing was asked of the exchange after it
    assert out.next_index == 1  # the series that met the restriction is the first to retry
    assert out.not_attempted == (DEFAULT_PLAN[2], DEFAULT_PLAN[3])
    assert out.failed[0].failure_recorded and failures(db)[(BTC, "5m")] == 1


def test_a_failed_server_time_attempts_nothing(db):
    fake = Fake(time_reply=status(500))
    out = run(db, fake)
    assert out.status is PlanStatus.PARTIAL and out.attempted == () and len(out.not_attempted) == 4
    assert fake.klines == [] and per_series(db) == {} and out.next_index == 0


def test_a_clock_going_backwards_after_a_fetch_stores_nothing_for_that_series_and_stops(db):
    # readings 1 and 2 time the server request, 3 is the first trust check, 4 follows the first series, 5 the second
    out = run(db, clock=Clock(S, shifts={5: -3_600_000}))
    assert out.status is PlanStatus.CLOCK_REFUSED and out.clock_refusal is not None
    assert [r.status for r in out.reports] == [
        SeriesStatus.STORED, SeriesStatus.CLOCK_REFUSED, SeriesStatus.NOT_ATTEMPTED, SeriesStatus.NOT_ATTEMPTED]
    assert per_series(db) == {(BTC, "1m"): WINDOW_SLOTS} and out.next_index == 1
    assert out.clock_history is not None  # the last ACCEPTED result, for the next call's `previous`


def test_a_clock_near_1970_is_refused(db):
    fake = Fake(server=1_000_000)
    out = run(db, fake, clock=Clock(1_000_000))
    assert out.status is PlanStatus.CLOCK_REFUSED and per_series(db) == {} and fake.klines == []


def test_a_database_failure_at_the_first_renewal_attempts_nothing(db, monkeypatch):
    def broken(engine_, lease):
        raise OperationalError("x", {}, Exception("down"))

    monkeypatch.setattr(plan_mod, "renew", broken)
    fake = Fake()
    out = run(db, fake)
    assert out.status is PlanStatus.DATABASE_FAILED and out.attempted == () and fake.requests == []


def test_a_database_failure_while_storing_stops_the_pass_and_is_recorded_once(db, monkeypatch):
    calls = []

    def broken(*args, **kwargs):
        calls.append(1)
        raise OperationalError("x", {}, Exception("down"))

    monkeypatch.setattr(plan_mod, "store_batch_fenced", broken)
    out = run(db)
    assert out.status is PlanStatus.DATABASE_FAILED and len(calls) == 1
    assert out.reports[0].status is SeriesStatus.DATABASE_FAILED and len(out.not_attempted) == 3
    assert per_series(db) == {} and out.next_index == 0


def test_an_unknown_commit_outcome_is_raised_and_never_recorded(db, monkeypatch):
    def unknown(*args, **kwargs):
        raise CommitOutcomeUnknown("lost")

    monkeypatch.setattr(plan_mod, "store_batch_fenced", unknown)
    with pytest.raises(CommitOutcomeUnknown):
        run(db)
    assert failures(db) == {}


# --- lease ---

def test_a_lost_lease_sends_nothing(db):
    lease = take(db)
    take_over(db)
    fake = Fake()
    with pytest.raises(LeaseLost):
        run(db, fake, lease)
    assert fake.requests == [] and per_series(db) == {}


def test_a_lease_lost_between_series_is_raised_and_the_later_series_are_not_written(db):
    fake = Fake()
    fake.on_klines = lambda number: take_over(db) if number == 2 else None  # while the second series is requested
    with pytest.raises(LeaseLost):
        run(db, fake)
    assert per_series(db) == {(BTC, "1m"): WINDOW_SLOTS}  # what was committed before the takeover stays


def test_the_lease_is_renewed_before_every_request_and_every_write(db, monkeypatch):
    events, real = [], plan_mod.renew

    def spy(*args):
        events.append("renew")
        return real(*args)

    monkeypatch.setattr(plan_mod, "renew", spy)
    fake = Fake()

    def replies(request):
        events.append(request.url.path.rsplit("/", 1)[1])
        return fake(request)

    run_ingestion_plan(db, take(db), replies, DEFAULT_PLAN, local_ms=Clock(S), max_series=2)
    assert events == ["renew", "time", "renew", "klines", "renew", "renew", "klines", "renew"]


# --- boundaries ---

def test_only_the_allowed_paths_and_hosts_are_ever_requested(db):
    fake = Fake()
    run(db, fake, plan=DEFAULT_PLAN, max_series=16)
    assert {r.url.path for r in fake.requests} == {TIME, KLINES}
    assert {r.url.host for r in fake.requests} <= {"data-api.binance.vision"}
    assert all(r.method == "GET" for r in fake.requests)


def test_the_module_cannot_reach_a_real_network_and_nothing_runs_it():
    import ast
    from pathlib import Path

    from tradeplat.core.config import ROOT
    src = (ROOT / "tradeplat" / "market_data" / "ingestion_plan.py").read_text(encoding="utf-8")
    assert "MockTransport" in src and "HTTPTransport" not in src and "httpx.Client" not in src
    tree = ast.parse(src)
    assert not any(isinstance(n, ast.While) for n in ast.walk(tree)), "no loop that could poll"
    users = [str(p) for p in Path(ROOT, "tradeplat").rglob("*.py") if "ingestion_plan" in p.read_text(encoding="utf-8")
             and p.name != "ingestion_plan.py"]
    assert users == []
    assert "acquire(" not in src and "scheduler" not in src.lower()
