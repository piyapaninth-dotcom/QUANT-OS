"""The offline single ingestion cycle (D-019).

Tests using `db` run twice: on the SQLite stand-in for the lease guard (logic only, proves NOTHING about locks, expiry
or concurrency) and on real PostgreSQL. The exchange is always a fake reply function; no test can reach the network.
"""
import ast
import functools
import time

import httpx
import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import InvalidRequestError, OperationalError
from sqlalchemy.orm import Session

from tests import test_lease, test_sync_writers
from tests.binance_helpers import FakeHttp, kline_row, ok, status
from tests.test_lease import counts, during_write, expire, row, take, terminate
from tests.test_market_integrity import blocked
from tests.test_sync_writers import issues, state
from tradeplat.core.config import ROOT
from tradeplat.core.timeframes import Timeframe
from tradeplat.db import CandleRow
from tradeplat.market_data import ingestion_cycle as cycle_mod
from tradeplat.market_data import lease as lease_mod
from tradeplat.market_data.closure import measure_offset
from tradeplat.market_data.ingestion_cycle import WINDOW_SLOTS, CycleStatus, run_ingestion_cycle
from tradeplat.market_data.lease import CommitOutcomeUnknown, LeaseLost
from tradeplat.market_data.providers.binance.adapter import BinanceSpotAdapter, make_transport
from tradeplat.market_data.trusted_clock import ClockRefusal, TrustedNow

M = 60_000
BASE = 1_800_000_000_000  # on the minute grid
S = BASE + 30_000  # the default exchange and local time
E = BASE - M  # newest slot of the default window: floor(S - 1_000 - 62_000)
START = E - (WINDOW_SLOTS - 1) * M
RECENT = (E - 2 * M, E - M, E)  # enough where the full window is not the point
TIME, KLINES = "/api/v3/time", "/api/v3/klines"

# Fixtures shared with the lease and writer tests. Assigned, not imported, so a test parameter is not a redefinition.
db = test_sync_writers.db
engine, quick = test_lease.engine, test_lease.quick
sqlite_engine, stand_in = test_lease.sqlite_engine, test_lease.stand_in


class Clock:
    """The local clock. `shifts` changes what the n-th and later readings return: reading 1 and 2 time the server-time
    request, 3 is the first trust check, 4 is the one after the fetch."""

    def __init__(self, now=S, shifts=None):
        self.now, self.shifts, self.reads = now, shifts or {}, 0

    def __call__(self):
        self.reads += 1
        applied = [v for k, v in sorted(self.shifts.items()) if k <= self.reads]
        return self.now + (applied[-1] if applied else 0)


def minute_row(open_ms, **over):
    return kline_row(open_ms, Timeframe.M1, **over)


class Exchange:
    """A fake Binance. `pages` replaces the n-th klines reply: a Response, an exception, or rows -> rows."""

    def __init__(self, opens=None, *, server=S, pages=None, time_reply=None, row_over=None):
        self.opens = list(range(START, E + M, M)) if opens is None else list(opens)
        self.server, self.pages, self.time_reply = server, pages or {}, time_reply
        self.row_over = row_over or {}
        self.requests, self.on_klines = [], None

    def __call__(self, request):
        self.requests.append(request)
        if request.url.path == TIME:
            if isinstance(self.time_reply, Exception):
                raise self.time_reply
            return self.time_reply or ok({"serverTime": self.server})
        assert request.url.path == KLINES
        number = len(self.klines)
        if self.on_klines:
            self.on_klines(number)
        q = request.url.params
        wanted = [t for t in self.opens if int(q["startTime"]) <= t <= int(q["endTime"])][:int(q["limit"])]
        rows = [minute_row(t, **self.row_over) for t in wanted]
        reply = self.pages.get(number)
        if isinstance(reply, Exception):
            raise reply
        if isinstance(reply, httpx.Response):
            return reply
        return ok(reply(rows) if reply else rows)

    @property
    def klines(self):
        return [dict(r.url.params) for r in self.requests if r.url.path == KLINES]


def run(db_, exchange=None, lease=None, clock=None, **kwargs):
    fake = exchange or Exchange(RECENT)  # a callable object, which the cycle refuses: forward through a function
    return run_ingestion_cycle(
        db_, lease or take(db_), lambda request: fake(request), local_ms=clock or Clock(), **kwargs)


def stored_times(db_):
    with Session(db_) as s:
        return list(s.scalars(select(CandleRow.open_time_ms).order_by(CandleRow.open_time_ms)))


def assert_failed_once(db_, outcome, status_, error):
    """Nothing stored, exactly one failure counted, ownership untouched."""
    assert (outcome.status, outcome.failure_recorded, outcome.record_error) == (status_, True, None)
    assert outcome.stored is None and counts(db_) == (0, 0)
    saved = state(db_)
    assert (saved.consecutive_failures, saved.newest_open_time_ms) == (1, None)
    assert saved.last_error == outcome.error and outcome.error.startswith(error)
    assert row(db_).fencing_token == 1


# --- offline boundary ---

def forbidden(*args, **kwargs):
    pytest.fail("a refused reply must not cause any work")


class Untouchable:
    """Stands in for the engine and the lease: any use of them fails the test."""

    def __getattr__(self, name):
        forbidden()


class Sender:
    def send(self, request):
        forbidden()

    @classmethod
    def class_send(cls, request):
        forbidden()

    def __call__(self, request):
        forbidden()


async def async_reply(request):
    forbidden()


@pytest.mark.parametrize("replies", [
    None, 42, "https://data-api.binance.vision", Sender().send, Sender.class_send, Sender(),
    functools.partial(forbidden), async_reply, Sender, httpx.Client(), httpx.Client().send,
    httpx.HTTPTransport(), httpx.HTTPTransport().handle_request, httpx.HTTPTransport,
    httpx.MockTransport(forbidden), make_transport(http_transport=httpx.MockTransport(forbidden)),
    BinanceSpotAdapter(FakeHttp()),
    BinanceSpotAdapter(FakeHttp()).server_time, BinanceSpotAdapter,
], ids=[
    "none", "number", "url", "bound method", "bound class method", "callable object",
    "partial", "async function", "class", "client", "client.send",
    "http transport", "http transport.handle_request", "http transport class",
    "mock transport", "transport wrapper", "adapter",
    "adapter method", "adapter class",
])
def test_anything_but_a_plain_function_is_refused_before_any_work(replies, monkeypatch):
    # If the check ever lets one through, building the transport fails first, so nothing can be sent.
    for name in ("make_transport", "renew", "store_batch_fenced", "record_sync_failure_fenced"):
        monkeypatch.setattr(cycle_mod, name, forbidden)
    with pytest.raises(TypeError, match="plain synchronous function"):
        run_ingestion_cycle(Untouchable(), Untouchable(), replies, local_ms=forbidden)


@pytest.mark.parametrize("kind", ["def", "lambda"])
def test_a_plain_function_receives_every_request(db, kind):
    exchange = Exchange()

    def defined(request):
        return exchange(request)

    replies = defined if kind == "def" else lambda request: exchange(request)
    outcome = run_ingestion_cycle(db, take(db), replies, local_ms=Clock())
    assert outcome.status is CycleStatus.STORED
    assert [r.url.path for r in exchange.requests] == [TIME, KLINES, KLINES]


def test_the_cycle_only_ever_builds_a_mock_transport(db, monkeypatch):
    built, real = [], cycle_mod.make_transport

    def spy(*args, **kwargs):
        built.append((args, kwargs))
        return real(*args, **kwargs)

    monkeypatch.setattr(cycle_mod, "make_transport", spy)
    exchange = Exchange()
    run(db, exchange)
    ((args, kwargs),) = built
    assert args == () and type(kwargs["http_transport"]) is httpx.MockTransport
    assert [r.url.path for r in exchange.requests] == [TIME, KLINES, KLINES]
    assert {r.url.host for r in exchange.requests} == {"data-api.binance.vision"}


def test_nothing_in_the_application_runs_the_cycle_and_it_has_no_loop_or_acquisition():
    sources = [p for p in [*(ROOT / "tradeplat").rglob("*.py"), *(ROOT / "scripts").rglob("*.py")]
               if p.name != "ingestion_cycle.py"]
    assert sources and not [p for p in sources if "ingestion_cycle" in p.read_text(encoding="utf-8")]
    tree = ast.parse((ROOT / "tradeplat" / "market_data" / "ingestion_cycle.py").read_text(encoding="utf-8"))
    assert not [n for n in ast.walk(tree) if isinstance(n, (ast.While, ast.AsyncFunctionDef))]
    names = {a.name for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) for a in n.names}
    assert not names & {"acquire", "release"}


# --- success and pagination ---

def test_a_full_window_is_stored_with_two_exact_requests(db):
    exchange = Exchange()
    outcome = run(db, exchange)
    assert (outcome.status, outcome.window, outcome.missing_slots) == (CycleStatus.STORED, (START, E), 0)
    assert (outcome.stored.inserted, outcome.failure_recorded, outcome.error) == (1_440, False, None)
    assert exchange.klines == [
        {"symbol": "BTCUSDT", "interval": "1m", "startTime": str(START), "endTime": str(E), "limit": "1000"},
        {"symbol": "BTCUSDT", "interval": "1m", "startTime": str(START + 1_000 * M), "endTime": str(E),
         "limit": "440"},
    ]
    assert stored_times(db) == list(range(START, E + M, M))
    saved = state(db)
    assert (saved.exchange, saved.symbol, saved.timeframe) == ("binance", "BTCUSDT", "1m")
    assert (saved.newest_open_time_ms, saved.consecutive_failures) == (E, 0)
    assert outcome.clock_history == TrustedNow(S, S, S, False)


def test_a_short_first_page_needs_no_second_and_reports_missing_slots(db):
    exchange = Exchange(RECENT)
    outcome = run(db, exchange)
    assert (outcome.status, outcome.missing_slots) == (CycleStatus.STORED_WITH_MISSING, WINDOW_SLOTS - 3)
    assert len(exchange.klines) == 1 and stored_times(db) == list(RECENT)


def test_an_empty_second_page_still_stores_the_first(db):
    outcome = run(db, Exchange(pages={2: lambda rows: []}))
    assert (outcome.status, outcome.missing_slots, outcome.stored.inserted) == (
        CycleStatus.STORED_WITH_MISSING, 440, 1_000)


def test_rows_in_any_order_are_stored(db):
    outcome = run(db, Exchange(RECENT, pages={1: lambda rows: rows[::-1]}))
    assert outcome.stored.inserted == 3 and stored_times(db) == list(RECENT)


def test_lease_is_renewed_before_every_slow_step(db, monkeypatch):
    events, real = [], cycle_mod.renew

    def renew_spy(*args):
        events.append("renew")
        return real(*args)

    exchange = Exchange()
    monkeypatch.setattr(cycle_mod, "renew", renew_spy)

    def replies(request):
        events.append(request.url.path.rsplit("/", 1)[1])
        return exchange(request)

    run(db, replies)
    assert events == ["renew", "time", "renew", "klines", "renew", "klines", "renew"]


@pytest.mark.parametrize("pages", [
    {1: lambda rows: [*rows[:-1], minute_row(int(rows[-1][0]) + 30_000)]},  # off-grid next_start_ms
    {2: lambda rows: [*rows[:-1], rows[0]]},  # a full second page that does not reach the end: still truncated
], ids=["off-grid cursor", "second page truncated"])
def test_pagination_that_cannot_be_completed_stores_nothing(db, pages):
    exchange = Exchange(pages=pages)
    assert_failed_once(db, run(db, exchange), CycleStatus.INCOMPLETE_FETCH, "IncompleteFetch")
    assert len(exchange.klines) == min(pages)


@pytest.mark.parametrize("reply", [
    ok({"not": "a list"}), ok([["too", "short"]]), ok([minute_row(E + M)]), ok([minute_row(START)]),
], ids=["not a list", "bad row", "forming candle beyond the window", "overlaps the first page"])
def test_a_bad_second_page_discards_the_first(db, reply):
    exchange = Exchange(pages={2: reply})
    assert_failed_once(db, run(db, exchange), CycleStatus.PROVIDER_FAILED, "MalformedResponse at " + KLINES)


@pytest.mark.parametrize(("reply", "error", "retry_after"), [
    (httpx.ReadTimeout("slow"), "ProviderUnavailable", None),
    (status(418, headers={"retry-after": "300"}), "ProviderBanned", 300),
    (status(429, headers={"retry-after": "120"}), "RateLimited", 120),
    (status(451), "GeoRestricted", None),
], ids=["timeout", "418", "429", "451"])
def test_provider_failures_on_the_second_page(db, reply, error, retry_after):
    exchange = Exchange()
    outcome = run(db, lambda request: _from_page_two(exchange, request, reply))
    assert_failed_once(db, outcome, CycleStatus.PROVIDER_FAILED, error)
    assert outcome.retry_after_s == retry_after


def _from_page_two(exchange, request, reply):
    """Page one normally; every later klines attempt (the transport may retry) gets `reply`."""
    response = exchange(request)
    if request.url.path == KLINES and request.url.params["startTime"] != str(START):
        if isinstance(reply, Exception):
            raise reply
        return reply
    return response


def test_a_provider_failure_on_server_time_requests_no_candles(db):
    exchange = Exchange(time_reply=status(451))
    assert_failed_once(db, run(db, exchange), CycleStatus.PROVIDER_FAILED, "GeoRestricted")
    assert exchange.klines == []


def test_an_empty_response_is_a_failure(db):
    assert_failed_once(db, run(db, Exchange([])), CycleStatus.NO_DATA, "NoData")


# --- what the writer decides ---

def test_identical_candles_are_a_success_the_second_time(db):
    lease = take(db)
    run(db, lease=lease)
    outcome = run(db, lease=lease)
    assert (outcome.status, outcome.stored.already_stored, outcome.stored.inserted) == (
        CycleStatus.STORED_WITH_MISSING, 3, 0)
    assert issues(db) == []


def test_conflicts_only_are_counted_once_by_the_writer(db):
    lease = take(db)
    run(db, lease=lease)
    outcome = run(db, Exchange(RECENT, row_over={"c": "106"}), lease=lease)
    assert (outcome.status, outcome.failure_recorded) == (CycleStatus.NO_USABLE_CANDLE, True)
    assert outcome.stored.conflicts_with_stored == 3
    assert (state(db).consecutive_failures, state(db).newest_open_time_ms) == (1, E)


def test_rejected_only_is_counted_once_and_advances_nothing(db):
    outcome = run(db, Exchange(RECENT, row_over={"h": "1"}))
    assert (outcome.status, outcome.stored.rejected_recorded) == (CycleStatus.NO_USABLE_CANDLE, 3)
    assert (state(db).consecutive_failures, state(db).newest_open_time_ms) == (1, None)
    assert counts(db) == (0, 3)


def test_disagreeing_duplicates_are_not_stored(db):
    outcome = run(db, Exchange(RECENT, pages={1: lambda rows: [*rows, minute_row(E, c="106")]}))
    assert (outcome.stored.inserted, outcome.stored.duplicate_conflicts_recorded) == (2, 1)
    assert E not in stored_times(db)


# --- clock ---

@pytest.mark.parametrize("round_trip", [0, 1, 1_999, 2_000])
def test_the_lowered_ceiling_never_passes_the_exchange_time(round_trip):
    offset = measure_offset(S, S - 5_000, S - 5_000 + round_trip)
    lowered = cycle_mod.exchange_now_ms(offset.measured_at_ms, offset) - cycle_mod.MAX_ROUND_TRIP_MS // 2
    assert S - 1_000 <= lowered <= S


@pytest.mark.parametrize("shifts", [{3: 90_000}, {4: 90_000}], ids=["after the measurement", "during the fetch"])
def test_a_forward_jump_does_not_move_the_window(db, shifts):
    exchange = Exchange([*RECENT, E + M])  # the exchange also has the candle that is still forming
    outcome = run(db, exchange, clock=Clock(shifts=shifts))
    assert outcome.window == (START, E) and stored_times(db) == list(RECENT)


@pytest.mark.parametrize(("round_trip", "server", "newest"), [
    (0, E + 63_000, E), (0, E + 62_999, E - M), (2_000, E + 62_000, E), (2_000, E + 61_999, E - M),
], ids=["rtt 0 closed", "rtt 0 one ms early", "rtt 2000 closed", "rtt 2000 one ms early"])
def test_exact_closure_boundaries(db, round_trip, server, newest):
    half = round_trip // 2
    clock = Clock(server, {1: -half, 2: half})
    outcome = run(db, Exchange(RECENT, server=server), clock=clock)
    assert outcome.window[1] == newest and stored_times(db)[-1] == newest


def test_a_suspicious_but_plausible_offset_proceeds_and_is_flagged(db):
    outcome = run(db, Exchange(RECENT, server=S + 5_000))
    assert outcome.clock_suspicious and outcome.status is CycleStatus.STORED_WITH_MISSING


# Plain numbers only: a Clock or Exchange built here would be shared by the SQLite and PostgreSQL runs, and the second
# run would start with its readings already used up.
@pytest.mark.parametrize(("server_ahead_ms", "after_shift_ms", "reason"), [
    (0, 2_001, "took 2001 ms"),
    (60_001, 0, "differs from ours"),
    (0, -1, "went backwards"),
], ids=["slow", "implausible", "backwards during the request"])
def test_a_rejected_measurement_requests_no_candles(db, monkeypatch, server_ahead_ms, after_shift_ms, reason):
    exchange = Exchange(RECENT, server=S + server_ahead_ms)
    clock = Clock(shifts={2: after_shift_ms})  # reading 2 is the one taken after the server-time request
    recorded, record = [], cycle_mod.record_sync_failure_fenced

    def spy(*args):
        recorded.append(args[-1])
        record(*args)

    monkeypatch.setattr(cycle_mod, "record_sync_failure_fenced", spy)
    assert clock.reads == 0 and exchange.requests == []
    outcome = run(db, exchange, clock=clock)
    assert_failed_once(db, outcome, CycleStatus.CLOCK_REFUSED, "ClockMeasurementRejected")
    (error,) = recorded
    assert reason in str(error)  # refused for this scenario's reason, not another one
    assert clock.reads == 2 and [r.url.path for r in exchange.requests] == [TIME]
    assert outcome.clock_history is None


@pytest.mark.parametrize(("shifts", "previous", "refusal"), [
    ({3: -1}, None, ClockRefusal.OFFSET_NOT_TRUSTED),
    ({}, TrustedNow(S + 1, S + 1, S + 1, False), ClockRefusal.LOCAL_CLOCK_BACKWARDS),
    ({}, TrustedNow(S - 10, S + 10, S + 10, False), ClockRefusal.EFFECTIVE_TIME_REGRESSED),
], ids=["older than the measurement", "local backwards", "effective regressed"])
def test_a_refusal_before_the_fetch(db, shifts, previous, refusal):
    exchange = Exchange(RECENT)
    outcome = run(db, exchange, clock=Clock(shifts=shifts), previous=previous)
    assert_failed_once(db, outcome, CycleStatus.CLOCK_REFUSED, "ClockUntrusted")
    assert (outcome.clock_refusal, outcome.clock_history) == (refusal, previous)
    assert exchange.klines == []


@pytest.mark.parametrize(("shifts", "refusal"), [
    ({3: 500, 4: 200}, ClockRefusal.LOCAL_CLOCK_BACKWARDS),
    ({4: -1}, ClockRefusal.OFFSET_NOT_TRUSTED),
    ({4: 600_001}, ClockRefusal.OFFSET_NOT_TRUSTED),
], ids=["backwards", "older than the measurement", "stale"])
def test_a_refusal_after_the_fetch_stores_nothing_and_keeps_only_history(db, shifts, refusal):
    exchange = Exchange(RECENT)
    outcome = run(db, exchange, clock=Clock(shifts=shifts))
    assert_failed_once(db, outcome, CycleStatus.CLOCK_REFUSED, "ClockUntrusted")
    assert outcome.clock_refusal is refusal and len(exchange.klines) == 1
    assert outcome.clock_history.local_ms == S + shifts.get(3, 0)  # the FIRST result, as history only


def test_an_untrusted_ceiling_refuses_without_falling_back(db, monkeypatch):
    monkeypatch.setattr(cycle_mod, "exchange_now_ms", lambda *args: None)
    exchange = Exchange(RECENT)
    assert_failed_once(db, run(db, exchange), CycleStatus.CLOCK_REFUSED, "ClockUntrusted")
    assert exchange.klines == []


# --- lease and failure recording ---

def take_over(db_):
    with db_.begin() as c:
        c.execute(text("UPDATE worker_lease SET fencing_token = fencing_token + 1"))


def test_a_lost_lease_sends_nothing(db):
    lease = take(db)
    take_over(db)
    exchange = Exchange(RECENT)
    with pytest.raises(LeaseLost):
        run(db, exchange, lease=lease)
    assert exchange.requests == [] and state(db) is None


@pytest.mark.parametrize("fails", [False, True], ids=["page two succeeds", "page two fails"])
def test_ownership_lost_during_a_fetch_is_raised_and_nothing_is_written(db, fails):
    exchange = Exchange(pages={2: status(451)} if fails else None)
    exchange.on_klines = lambda number: take_over(db) if number == 2 else None
    with pytest.raises(LeaseLost):
        run(db, exchange)
    assert counts(db) == (0, 0) and state(db) is None
    assert row(db).fencing_token == 2  # only the takeover raised it


def database_error():
    return OperationalError("SELECT secret", {"password": "hunter2"}, Exception("hunter2"))


def raising(error, calls=None):
    def fail(*args, **kwargs):
        if calls is not None:
            calls.append(args)
        raise error

    return fail


def test_a_database_error_at_renewal_is_recorded_once_and_sends_nothing(db, monkeypatch):
    monkeypatch.setattr(cycle_mod, "renew", raising(database_error()))
    exchange = Exchange(RECENT)
    assert_failed_once(db, run(db, exchange), CycleStatus.DATABASE_FAILED, "OperationalError")
    assert exchange.requests == []


def test_an_unavailable_database_is_reported_without_a_second_attempt(db, monkeypatch):
    lease, calls = take(db), []
    monkeypatch.setattr(cycle_mod, "renew", raising(database_error()))
    monkeypatch.setattr(cycle_mod, "record_sync_failure_fenced", raising(database_error(), calls))
    outcome = run(db, lease=lease)
    assert (outcome.status, outcome.failure_recorded, len(calls)) == (CycleStatus.DATABASE_FAILED, False, 1)
    assert (outcome.error, outcome.record_error) == ("OperationalError", "OperationalError")
    assert "hunter2" not in repr(outcome) and "secret" not in repr(outcome)


def test_a_refused_candle_write_rolls_back_and_is_recorded_once(db):
    lease = take(db)
    with blocked(db, "candles", "INSERT"):
        outcome = run(db, lease=lease)
    assert (outcome.status, outcome.failure_recorded) == (CycleStatus.DATABASE_FAILED, True)
    assert counts(db) == (0, 0) and state(db).consecutive_failures == 1


@pytest.mark.parametrize("where", ["renew", "store_batch_fenced", "record_sync_failure_fenced"])
def test_an_unknown_commit_outcome_is_raised_and_never_retried_or_recorded(db, monkeypatch, where):
    lease, calls, recorded = take(db), [], []
    monkeypatch.setattr(cycle_mod, where, raising(CommitOutcomeUnknown("cut"), calls))
    if where != "record_sync_failure_fenced":
        monkeypatch.setattr(cycle_mod, "record_sync_failure_fenced", lambda *args: recorded.append(args))
    with pytest.raises(CommitOutcomeUnknown):
        run(db, Exchange([] if where == "record_sync_failure_fenced" else RECENT), lease=lease)
    assert len(calls) == 1 and recorded == []


@pytest.mark.parametrize("error", [RuntimeError("bug"), InvalidRequestError("bug")], ids=["runtime", "session misuse"])
def test_a_programming_error_is_raised_and_not_recorded(db, error):
    with pytest.raises(type(error), match="bug"):
        run(db, Exchange(time_reply=error))
    assert state(db) is None


# --- PostgreSQL only: real locks, expiry and connections ---

def test_a_real_takeover_during_a_fetch_stores_nothing(engine):
    lease, exchange = take(engine), Exchange()

    def successor(number):
        if number == 2:
            expire(engine)
            take(engine, "holder-b")

    exchange.on_klines = successor
    with pytest.raises(LeaseLost):
        run(engine, exchange, lease=lease)
    assert counts(engine) == (0, 0) and state(engine) is None and row(engine).holder_id == "holder-b"


def test_expiry_during_a_slow_fetch_stores_nothing(engine):
    exchange = Exchange(RECENT)
    exchange.on_klines = lambda number: expire(engine)
    with pytest.raises(LeaseLost, match="expired"):
        run(engine, exchange)
    assert counts(engine) == (0, 0) and state(engine) is None


def test_each_page_request_follows_a_real_renewal(engine):
    exchange, beats = Exchange(), []
    exchange.on_klines = lambda number: beats.append(row(engine).heartbeat_at)
    lease = take(engine)
    taken_at = row(engine).heartbeat_at
    run(engine, exchange, lease=lease)
    assert taken_at < beats[0] < beats[1] < row(engine).heartbeat_at


def test_a_locked_lease_row_fails_without_requests(engine, quick):
    lease, exchange = take(engine), Exchange(RECENT)
    with engine.connect() as blocker, blocker.begin():
        blocker.execute(text("SELECT 1 FROM worker_lease FOR UPDATE"))
        outcome = run(engine, exchange, lease=lease)
    assert (outcome.status, outcome.failure_recorded) == (CycleStatus.DATABASE_FAILED, False)
    assert exchange.requests == [] and state(engine) is None


def test_a_refused_sync_state_write_rolls_the_candles_back(engine):
    lease = take(engine)
    with blocked(engine, "sync_state", "INSERT"):
        outcome = run(engine, lease=lease)
    assert (outcome.status, outcome.failure_recorded) == (CycleStatus.DATABASE_FAILED, False)
    assert counts(engine) == (0, 0) and state(engine) is None


def test_a_connection_cut_at_commit_is_unknown(engine, monkeypatch):
    lease, pids, real_check = take(engine), [], lease_mod._check
    during_write(monkeypatch, lambda s: pids.append(s.scalar(text("SELECT pg_backend_pid()"))))

    def check_then_cut(*args):
        real_check(*args)
        if pids:  # the final check after the write: the next thing sent is COMMIT
            terminate(engine, pids.pop())

    monkeypatch.setattr(lease_mod, "_check", check_then_cut)
    with pytest.raises(CommitOutcomeUnknown):
        run(engine, lease=lease)
    assert counts(engine) == (0, 0) and state(engine) is None


def test_a_full_window_is_stored_well_within_the_statement_timeout(engine):
    lease = take(engine)
    started = time.monotonic()
    outcome = run(engine, Exchange(), lease=lease)
    assert outcome.status is CycleStatus.STORED and counts(engine) == (1_440, 0)
    assert time.monotonic() - started < lease_mod.STATEMENT_TIMEOUT_MS / 1_000
