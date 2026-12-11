"""The offline backfill executor (M2-C2c). The exchange is a fake reply function: no network is reachable.

Tests using `db` run on the SQLite stand-in for the lease guard (logic only) and on real PostgreSQL in CI.
"""
import ast
import re
import weakref
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from tests import test_lease, test_sync_writers
from tests.binance_helpers import kline_row, ok, status
from tests.test_ingestion_cycle import Clock, take_over
from tests.test_lease import take
from tradeplat.core.config import ROOT
from tradeplat.core.timeframes import MONDAY_ANCHOR_MS, Timeframe
from tradeplat.db import CandleRow, SyncStateRow
from tradeplat.market_data import backfill as bf
from tradeplat.market_data.backfill import BackfillStatus, PageStatus, run_backfill
from tradeplat.market_data.backfill_plan import InvalidBackfillInput
from tradeplat.market_data.lease import CommitOutcomeUnknown, LeaseLost
from tradeplat.market_data.models import Exchange
from tradeplat.market_data.providers.binance.intervals import from_binance
from tradeplat.market_data.providers.binance.parsing import parse_kline_row
from tradeplat.market_data.repository import store_candles

WEEK = Timeframe.W1.duration_ms
BASE = MONDAY_ANCHOR_MS + 2_800 * WEEK
S = BASE + 30_000
TIME, KLINES = "/api/v3/time", "/api/v3/klines"
H1 = Timeframe.H1
H = H1.duration_ms
T0 = BASE - 3_000 * H  # slot 0; slot 2990 is long closed at S

db = test_sync_writers.db
engine, quick = test_lease.engine, test_lease.quick
sqlite_engine, stand_in = test_lease.sqlite_engine, test_lease.stand_in

BTC = "BTCUSDT"
SERIES = (Exchange.BINANCE, BTC, H1)


def slot(n, tf=H1):
    return (T0 if tf is H1 else BASE - 100 * tf.duration_ms) + n * tf.duration_ms


class Fake:
    """A fake Binance holding the slots for which `has(open_ms)` is true (default: all of them)."""

    def __init__(self, has=None, *, server=S):
        self.has, self.server = has or (lambda t: True), server
        self.requests, self.on_klines, self.override = [], None, None

    def __call__(self, request):
        self.requests.append(request)
        if request.url.path == TIME:
            return ok({"serverTime": self.server})
        assert request.url.path == KLINES, request.url.path
        if self.on_klines:
            self.on_klines(len(self.klines))
        q = request.url.params
        tf = from_binance(q["interval"])
        if self.override:
            return self.override(len(self.klines), q, tf)
        opens = range(int(q["startTime"]), int(q["endTime"]) + 1, tf.duration_ms)
        return ok([kline_row(t, tf) for t in list(opens)[:int(q["limit"])] if self.has(t)])

    @property
    def klines(self):
        return [dict(r.url.params) for r in self.requests if r.url.path == KLINES]


_LEASES = weakref.WeakKeyDictionary()


def holder(db_):
    """One lease per database, taken on first use: a test may call run() several times."""
    if db_ not in _LEASES:
        _LEASES[db_] = take(db_)
    return _LEASES[db_]


def run(db_, fake=None, lease=None, clock=None, series=SERIES, first=0, last=2_999, **kw):
    fake = fake or Fake()
    tf = series[2]
    start, end = (slot(first, tf), slot(last, tf))
    return run_backfill(db_, lease or holder(db_), lambda request: fake(request), series, target_start_ms=start,
                        target_end_ms=end, local_ms=clock or Clock(S), **kw)


def stored_slots(db_, symbol=BTC, tf="1h"):
    with Session(db_) as s:
        return set(s.scalars(select(CandleRow.open_time_ms).where(CandleRow.symbol == symbol,
                                                                  CandleRow.timeframe == tf)))


def want(first, last, tf=H1):
    return {slot(n, tf) for n in range(first, last + 1)}


# --- the happy path and its boundaries ---

@pytest.mark.parametrize("count, pages", [(1, [1]), (999, [999]), (1000, [1000]), (1001, [1000, 1]),
                                          (2500, [1000, 1000, 500])])
def test_a_range_is_fetched_in_pages_of_at_most_a_thousand_and_verified_in_storage(db, count, pages):
    fake = Fake()
    out = run(db, fake, first=10, last=9 + count)
    assert out.status is BackfillStatus.COMPLETE
    assert [p.request.slots for p in out.pages] == pages and all(p.status is PageStatus.STORED for p in out.pages)
    assert [int(k["limit"]) for k in fake.klines] == pages
    assert stored_slots(db) == want(10, 9 + count)
    assert (out.initial_missing, out.remaining_missing, out.verified_repaired) == (count, 0, count)
    assert out.inserted == count and out.deferred_slots == 0
    assert [p.verified_repaired for p in out.pages] == pages


def test_a_repeated_run_does_nothing_and_asks_the_exchange_for_nothing(db):
    run(db, first=0, last=1_499)
    fake = Fake()
    out = run(db, fake, first=0, last=1_499)
    assert out.status is BackfillStatus.COMPLETE and out.pages == () and out.initial_missing == 0
    assert fake.klines == [] and out.inserted == 0


def test_only_the_missing_slots_are_requested_and_present_ones_are_never_touched(db):
    run(db, Fake(lambda t: t not in want(100, 101) | {slot(300)}), first=0, last=499)
    before = stored_slots(db)
    assert before == want(0, 499) - want(100, 101) - {slot(300)}
    fake = Fake()
    out = run(db, fake, first=0, last=499)
    assert [(int(k["startTime"]), int(k["endTime"])) for k in fake.klines] == [
        (slot(100), slot(101)), (slot(300), slot(300))]
    assert out.status is BackfillStatus.COMPLETE and out.inserted == 3 and out.verified_repaired == 3
    assert stored_slots(db) == want(0, 499)


def test_weekly_candles_sit_on_the_monday_grid(db):
    series = (Exchange.BINANCE, BTC, Timeframe.W1)
    out = run(db, series=series, first=0, last=29)
    assert out.status is BackfillStatus.COMPLETE
    opens = stored_slots(db, tf="1w")
    assert len(opens) == 30 and all((t - MONDAY_ANCHOR_MS) % WEEK == 0 for t in opens)


# --- short, empty and bad pages are never read as absence ---

def test_a_short_page_leaves_the_missing_slots_missing_and_they_are_planned_again(db):
    exchange_has = lambda t: t not in want(40, 44)  # noqa: E731
    out = run(db, Fake(exchange_has), first=0, last=99)
    assert out.status is BackfillStatus.PARTIAL and out.remaining_missing == 5 and out.verified_repaired == 95
    assert out.pages[0].missing_after == 5 and out.pages[0].verified_repaired == 95
    fake = Fake(exchange_has)
    again = run(db, fake, first=0, last=99)
    assert [(int(k["startTime"]), int(k["endTime"])) for k in fake.klines] == [(slot(40), slot(44))]
    assert again.status is BackfillStatus.NO_DATA and again.remaining_missing == 5  # still not "complete"


def test_an_empty_page_is_no_data_not_absence_and_stores_nothing(db):
    out = run(db, Fake(lambda t: False), first=0, last=99)
    assert out.status is BackfillStatus.NO_DATA and out.pages[0].status is PageStatus.NO_DATA
    assert stored_slots(db) == set() and out.remaining_missing == 100 and out.verified_repaired == 0


def test_a_reply_outside_the_requested_range_is_refused_and_nothing_is_stored(db):
    fake = Fake()
    fake.override = lambda n, q, tf: ok([kline_row(int(q["startTime"]), tf), kline_row(int(q["endTime"]) + H, tf)])
    out = run(db, fake, first=0, last=9)
    assert out.pages[0].status is PageStatus.PROVIDER_FAILED and stored_slots(db) == set()
    assert out.status is BackfillStatus.PARTIAL and out.remaining_missing == 10


def test_an_invalid_candle_is_rejected_and_its_slot_stays_missing(db):
    fake = Fake()
    fake.override = lambda n, q, tf: ok([kline_row(slot(t), tf) if t != 3 else kline_row(slot(3), tf, h="80", low="90")
                                         for t in range(10)])
    out = run(db, fake, first=0, last=9)
    assert out.status is BackfillStatus.PARTIAL and out.rejected == 1 and out.remaining_missing == 1
    assert stored_slots(db) == want(0, 9) - {slot(3)}


def test_duplicate_identical_rows_collapse_to_one_candle(db):
    fake = Fake()
    fake.override = lambda n, q, tf: ok([*(kline_row(slot(t), tf) for t in range(8)), kline_row(slot(4), tf)])
    out = run(db, fake, first=0, last=9)  # nine rows: eight different slots and a repeat of slot 4
    assert out.inserted == 8 and out.conflicts == out.rejected == 0 and stored_slots(db) == want(0, 7)
    assert out.remaining_missing == 2 and out.status is BackfillStatus.PARTIAL


def test_a_page_the_adapter_calls_complete_can_still_hold_a_hole_and_storage_decides(db):
    """Ten slots asked, ten rows back, one a repeat, the LAST slot present: the adapter says truncated=False, but slot 0
    is missing. Only the storage re-read may decide what was repaired."""
    fake = Fake()
    fake.override = lambda n, q, tf: ok([*(kline_row(slot(t), tf) for t in range(1, 10)), kline_row(slot(5), tf)]
                                        if n == 1 else [kline_row(int(q["startTime"]), tf)])
    out = run(db, fake, first=0, last=9)
    assert out.pages[0].status is PageStatus.STORED and out.pages[0].missing_after == 1
    assert out.status is BackfillStatus.PARTIAL and out.inserted == 9 and out.verified_repaired == 9
    assert (out.initial_missing, out.remaining_missing) == (10, 1) and stored_slots(db) == want(1, 9)
    again = run(db, fake, first=0, last=9)  # the next run plans exactly the one missing slot
    assert [(int(k["startTime"]), int(k["endTime"])) for k in fake.klines[1:]] == [(slot(0), slot(0))]
    assert again.status is BackfillStatus.COMPLETE and again.initial_missing == 1 and stored_slots(db) == want(0, 9)


def test_overlapping_target_ranges_never_refetch_what_is_stored(db):
    run(db, first=0, last=1_500)
    fake = Fake()
    out = run(db, fake, first=1_000, last=2_500)
    assert [(int(k["startTime"]), int(k["endTime"])) for k in fake.klines] == [(slot(1_501), slot(2_500))]
    assert out.status is BackfillStatus.COMPLETE and out.inserted == 1_000 and out.already_stored == 0
    assert stored_slots(db) == want(0, 2_500)


def test_a_full_size_page_that_does_not_reach_the_end_of_its_range_is_not_trusted(db):
    fake = Fake()  # ten rows for a ten-slot range, but one is a repeat, so the range is not covered
    fake.override = lambda n, q, tf: ok([*(kline_row(slot(t), tf) for t in range(9)), kline_row(slot(4), tf)])
    out = run(db, fake, first=0, last=9)
    assert out.pages[0].status is PageStatus.INCOMPLETE_FETCH and stored_slots(db) == set()
    assert out.status is BackfillStatus.PARTIAL and out.remaining_missing == 10


def test_a_conflicting_candle_written_meanwhile_is_kept_and_recorded_not_replaced(db):
    def intruder(number):
        if number == 1:  # another writer stores a DIFFERENT candle for slot 5 while the page is in flight
            with Session(db) as s, s.begin():
                row = kline_row(slot(5), H1, h="1000", c="999")
                store_candles(s, [parse_kline_row(row, symbol=BTC, timeframe=H1, fetched_at=datetime.now(UTC))])

    fake = Fake()
    fake.on_klines = intruder
    out = run(db, fake, first=0, last=9)
    assert out.conflicts == 1 and out.inserted == 9 and out.status is BackfillStatus.COMPLETE
    with Session(db) as s:
        close = s.scalar(select(CandleRow.close).where(CandleRow.open_time_ms == slot(5)))
    assert str(close).startswith("999")  # the stored candle is untouched


# --- budget and resuming ---

def test_work_is_bounded_deferred_work_is_reported_and_later_runs_resume_without_a_cursor(db):
    fake = Fake()
    out = run(db, fake, first=0, last=2_990, max_requests=1)
    assert len(fake.klines) == 1 and out.status is BackfillStatus.PARTIAL
    assert (out.deferred_slots, out.remaining_missing, out.verified_repaired) == (1_991, 1_991, 1_000)
    assert out.plan is not None and not out.plan.covers_all_missing
    out = run(db, fake, first=0, last=2_990, max_requests=1)
    assert out.status is BackfillStatus.PARTIAL and out.remaining_missing == 991
    out = run(db, fake, first=0, last=2_990, max_requests=1)
    assert out.status is BackfillStatus.COMPLETE and stored_slots(db) == want(0, 2_990)
    assert [int(k["limit"]) for k in fake.klines] == [1000, 1000, 991]


# --- provider restrictions ---

@pytest.mark.parametrize("code, restriction", [(429, "RATE_LIMITED"), (418, "BANNED"), (451, "GEO_RESTRICTED")])
def test_a_restriction_stops_the_run_and_no_later_page_is_requested(db, code, restriction):
    fake = Fake()
    fake.override = lambda n, q, tf: (ok([kline_row(t, tf) for t in range(int(q["startTime"]),
                                                                         int(q["endTime"]) + 1, tf.duration_ms)])
                                      if n == 1 else status(code, headers={"Retry-After": "30"}))
    out = run(db, fake, first=0, last=2_990, max_requests=4)
    assert out.status is BackfillStatus.PROVIDER_RESTRICTED and out.provider_restriction == restriction
    assert len(fake.klines) == 2  # the first stored, the second refused, the third never sent
    assert [p.status for p in out.pages] == [PageStatus.STORED, PageStatus.NOT_ATTEMPTED, PageStatus.NOT_ATTEMPTED]
    assert out.verified_repaired == 1_000 and len(stored_slots(db)) == 1_000


def test_a_failed_server_time_request_attempts_nothing(db):
    out = run_backfill(db, take(db), lambda request: httpx.Response(500), SERIES, target_start_ms=slot(0),
                       target_end_ms=slot(9), local_ms=Clock(S))
    assert out.status is BackfillStatus.PARTIAL and out.pages == () and stored_slots(db) == set()


# --- clock ---

def test_a_clock_that_jumps_back_after_the_fetch_stores_nothing(db):
    out = run(db, clock=Clock(S, shifts={4: -3_600_000}), first=0, last=9)
    assert out.status is BackfillStatus.CLOCK_REFUSED and out.clock_refusal is not None
    assert stored_slots(db) == set() and out.pages[0].status is PageStatus.NOT_ATTEMPTED


def test_a_target_that_is_not_closed_yet_is_refused_before_any_page_is_requested(db):
    fake = Fake()
    with pytest.raises(InvalidBackfillInput):
        run_backfill(db, take(db), lambda r: fake(r), SERIES, target_start_ms=slot(2_990),
                     target_end_ms=BASE + 5 * H, local_ms=Clock(S))
    assert fake.klines == [] and stored_slots(db) == set()


# --- lease, crashes and restarts ---

def test_a_lost_lease_sends_nothing(db):
    lease = take(db)
    take_over(db)
    fake = Fake()
    with pytest.raises(LeaseLost):
        run(db, fake, lease, first=0, last=9)
    assert fake.requests == [] and stored_slots(db) == set()


def test_a_lease_lost_during_a_later_page_is_raised_and_only_the_first_page_stays(db):
    fake = Fake()
    fake.on_klines = lambda n: take_over(db) if n == 2 else None  # while the second page is requested
    with pytest.raises(LeaseLost):
        run(db, fake, first=0, last=2_990)
    assert stored_slots(db) == want(0, 999)
    taken = holder(db)  # the new holder carries the token the takeover wrote
    out = run(db, Fake(), taken.__class__(taken.name, taken.holder_id, taken.fencing_token + 1, taken.expires_at),
              first=0, last=2_990)  # it re-derives the rest from storage
    assert out.status is BackfillStatus.COMPLETE and out.initial_missing == 1_991


def test_the_lease_is_renewed_before_every_request_and_every_write(db, monkeypatch):
    events, real = [], bf.renew

    def spy(*args):
        events.append("renew")
        return real(*args)

    monkeypatch.setattr(bf, "renew", spy)
    fake = Fake()

    def replies(request):
        events.append(request.url.path.rsplit("/", 1)[1])
        return fake(request)

    run_backfill(db, take(db), replies, SERIES, target_start_ms=slot(0), target_end_ms=slot(1_500),
                 local_ms=Clock(S))
    assert events == ["renew", "time", "renew", "klines", "renew", "renew", "klines", "renew"]


def test_a_crash_after_the_request_and_before_the_write_loses_nothing_that_was_stored(db, monkeypatch):
    def crash(*args, **kwargs):
        raise CommitOutcomeUnknown("lost before the commit")

    real = bf.store_batch_fenced
    monkeypatch.setattr(bf, "store_batch_fenced", crash)
    with pytest.raises(CommitOutcomeUnknown):
        run(db, first=0, last=9)
    assert stored_slots(db) == set()
    monkeypatch.setattr(bf, "store_batch_fenced", real)
    out = run(db, first=0, last=9)  # the next run plans the same work again
    assert out.status is BackfillStatus.COMPLETE and stored_slots(db) == want(0, 9)


def test_a_commit_that_succeeded_but_was_not_acknowledged_is_not_retried_and_the_next_run_sees_it(db, monkeypatch):
    real, calls = bf.store_batch_fenced, []

    def lost_ack(*args, **kwargs):
        calls.append(1)
        real(*args, **kwargs)
        raise CommitOutcomeUnknown("acknowledgement lost")

    monkeypatch.setattr(bf, "store_batch_fenced", lost_ack)
    with pytest.raises(CommitOutcomeUnknown):
        run(db, first=0, last=9)
    assert len(calls) == 1 and stored_slots(db) == want(0, 9)
    monkeypatch.setattr(bf, "store_batch_fenced", real)
    fake = Fake()
    out = run(db, fake, first=0, last=9)
    assert out.status is BackfillStatus.COMPLETE and out.initial_missing == 0 and fake.klines == []


def test_a_database_failure_during_a_write_rolls_back_and_stops_the_run(db, monkeypatch):
    def broken(*args, **kwargs):
        raise OperationalError("x", {}, Exception("down"))

    monkeypatch.setattr(bf, "store_batch_fenced", broken)
    out = run(db, first=0, last=2_990)
    assert out.status is BackfillStatus.DATABASE_FAILED and stored_slots(db) == set()
    assert out.pages == () or all(p.status is not PageStatus.STORED for p in out.pages)


def test_page_failures_are_not_counted_in_sync_state(db):
    run(db, Fake(lambda t: False), first=0, last=9)
    with Session(db) as s:
        assert list(s.scalars(select(SyncStateRow))) == []


# --- inputs and boundaries ---

@pytest.mark.parametrize("series", [
    (Exchange.BINANCE, "DOGEUSDT", H1), (Exchange.BYBIT, BTC, H1), (Exchange.BINANCE, BTC, "1h"), None,
])
def test_only_allowed_series_are_accepted_and_nothing_is_touched(series):
    class Untouchable:
        def __getattr__(self, name):
            pytest.fail("a refused call must not touch the database")

    with pytest.raises((InvalidBackfillInput, TypeError)):
        run_backfill(Untouchable(), Untouchable(), lambda r: pytest.fail("no request"), series,
                     target_start_ms=slot(0), target_end_ms=slot(9), local_ms=Clock(S))


@pytest.mark.parametrize("kw", [{"max_requests": 0}, {"max_requests": 17}, {"max_requests": True}])
def test_a_bad_budget_is_refused_before_any_work(kw):
    with pytest.raises(InvalidBackfillInput):
        run_backfill(None, None, lambda r: pytest.fail("no request"), SERIES, target_start_ms=slot(0),
                     target_end_ms=slot(9), local_ms=Clock(S), **kw)  # type: ignore[arg-type]


def test_only_a_plain_synchronous_function_is_accepted():
    class Callable_:
        def __call__(self, request):
            pytest.fail("refused")

    for bad in (Callable_(), None, 42):
        with pytest.raises(TypeError):
            run_backfill(None, None, bad, SERIES, target_start_ms=slot(0), target_end_ms=slot(9),  # type: ignore[arg-type]
                         local_ms=Clock(S))


def test_only_the_allowed_paths_and_hosts_are_ever_requested(db):
    fake = Fake()
    run(db, fake, first=0, last=1_500)
    assert {r.url.path for r in fake.requests} == {TIME, KLINES}
    assert {r.url.host for r in fake.requests} <= {"data-api.binance.vision"}
    assert all(r.method == "GET" for r in fake.requests)


def test_the_module_cannot_reach_a_real_network_has_no_loop_and_nothing_else_runs_it():
    src = Path(ROOT, "tradeplat", "market_data", "backfill.py").read_text(encoding="utf-8")
    assert "MockTransport" in src and "HTTPTransport" not in src and "httpx.Client" not in src
    assert not any(isinstance(n, ast.While) for n in ast.walk(ast.parse(src))), "no loop that could poll"
    assert "acquire(" not in src and "scheduler" not in src.lower()
    importer = re.compile(r"market_data(\.| import )backfill\b(?!_)")
    users = [p.name for p in Path(ROOT, "tradeplat").rglob("*.py")
             if importer.search(p.read_text(encoding="utf-8")) and p.name != "backfill.py"]
    assert users == ["stream_integration.py"]  # M2-C7d: the one authorised caller, guarded in its own tests
