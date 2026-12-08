"""Safe repository writers: sync state and the same-key retry (D-018).

Tests using `db` run twice: on the SQLite stand-in for the guard (logic only, proves NOTHING about concurrency) and on
real PostgreSQL. Races, driver constraint names and lock behaviour are claimed only by the `engine` (PostgreSQL) tests.
"""
import threading
import time
from contextlib import contextmanager
from decimal import Decimal as D

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from tests.test_lease import SERIES, counts, engine, sqlite_engine, stand_in, statements, take  # noqa: F401
from tests.test_market_data_validation import NOW, T0, H, candle
from tests.test_market_integrity import blocked
from tradeplat.core.timeframes import Timeframe
from tradeplat.db import CandleRow, MarketDataIssue, SyncStateRow, as_utc
from tradeplat.market_data import lease as lease_mod
from tradeplat.market_data.lease import (
    CommitOutcomeUnknown,
    LeaseLost,
    record_sync_failure_fenced,
    store_batch_fenced,
)
from tradeplat.market_data.models import Exchange
from tradeplat.market_data.providers.base import ProviderUnavailable
from tradeplat.market_data.repository import StoreResult, store_batch, store_candles, sync_error_text
from tradeplat.market_data.validation import normalize_batch


@pytest.fixture(params=["sqlite stand-in", "postgres"])
def db(request):
    return request.getfixturevalue("engine" if request.param == "postgres" else "stand_in")


def at(slot, **over):
    """A valid closed candle `slot` hours after T0 (0 or negative)."""
    open_ms = T0 + slot * H
    return candle(open_time_ms=open_ms, provider_close_time_ms=open_ms + H - 1, **over)


def differing(slot):
    return at(slot, close=D("106"), source="other")


def invalid(slot):
    return at(slot, high=D("1"))


def batch(*candles):
    return normalize_batch(candles, NOW)


def write(db, lease, *candles):
    return store_batch_fenced(db, lease, batch(*candles), series=SERIES)


def state(db) -> SyncStateRow | None:
    with Session(db) as s:
        return s.scalar(select(SyncStateRow))


def issues(db) -> list[MarketDataIssue]:
    with Session(db) as s:
        return list(s.scalars(select(MarketDataIssue).order_by(MarketDataIssue.id)))


def stored(db) -> list[tuple[int, D]]:
    with Session(db) as s:
        return [(r.open_time_ms, r.close) for r in s.scalars(select(CandleRow).order_by(CandleRow.open_time_ms))]


def seeded(db):
    """A lease, one stored candle at slot -3 with progress there, and one recorded failure."""
    lease = take(db)
    write(db, lease, at(-3))
    record_sync_failure_fenced(db, lease, SERIES, RuntimeError("earlier"))
    return lease, state(db)


def assert_healthy(db, before, newest):
    after = state(db)
    assert (after.newest_open_time_ms, after.consecutive_failures, after.last_error) == (newest, 0, None)
    assert after.last_success_at == after.last_attempt_at > before.last_success_at


def assert_unhealthy(db, before, summary):
    after = state(db)
    assert (after.newest_open_time_ms, after.last_success_at) == (before.newest_open_time_ms, before.last_success_at)
    assert after.consecutive_failures == before.consecutive_failures + 1
    assert after.last_error == f"no usable candle: {summary} disagreeing duplicates"
    assert after.last_attempt_at > before.last_attempt_at


# --- classification ---

def test_first_write_creates_the_state(db):
    lease = take(db)
    assert write(db, lease, at(-1), at(0)).inserted == 2
    row = state(db)
    assert (row.exchange, row.symbol, row.timeframe) == ("binance", "BTCUSDT", "1h")
    assert (row.newest_open_time_ms, row.consecutive_failures, row.last_error) == (T0, 0, None)
    assert row.last_success_at == row.last_attempt_at is not None


def test_new_candles_advance_progress_and_reset_failures(db):
    lease, before = seeded(db)
    result = write(db, lease, at(-1))
    assert (result.inserted, result.no_usable_candle) == (1, False)
    assert_healthy(db, before, T0 - H)


def test_identical_candles_are_a_success(db):
    lease, before = seeded(db)
    assert write(db, lease, at(-3)) == StoreResult(already_stored=1)
    assert_healthy(db, before, T0 - 3 * H)
    assert issues(db) == []


def test_all_conflicts_commit_the_issue_but_count_as_a_failure(db):
    lease, before = seeded(db)
    result = write(db, lease, differing(-3))
    assert (result.conflicts_with_stored, result.no_usable_candle) == (1, True)
    assert_unhealthy(db, before, "1 conflicting, 0 rejected, 0")
    assert stored(db) == [(T0 - 3 * H, D("105"))]  # never overwritten
    (issue,) = issues(db)
    assert (issue.stored_values["close"], issue.proposed_values[0]["close"]) == ("105", "106")


def test_a_repeated_conflict_counts_each_time(db):
    lease, before = seeded(db)
    write(db, lease, differing(-3))
    write(db, lease, differing(-3))
    assert [i.occurrences for i in issues(db)] == [2]
    assert state(db).consecutive_failures == before.consecutive_failures + 2


def test_a_conflict_never_advances_progress(db):
    """A conflicting slot NEWER than every usable one: stored by another path, so the state is behind it."""
    lease, before = seeded(db)
    with Session(db) as s, s.begin():
        store_candles(s, [at(0)])
    write(db, lease, differing(0))
    assert state(db).newest_open_time_ms == T0 - 3 * H
    assert write(db, lease, at(-3), differing(0)).already_stored == 1  # mixed with an identical one: healthy ...
    assert_healthy(db, before, T0 - 3 * H)  # ... but only the identical one counts


def test_new_candles_mixed_with_conflicts_are_a_success(db):
    lease, before = seeded(db)
    write(db, lease, differing(-3), at(-1))
    assert_healthy(db, before, T0 - H)
    assert len(issues(db)) == 1


@pytest.mark.parametrize(("candles", "summary"), [
    ((invalid(-1),), "0 conflicting, 1 rejected, 0"),
    ((invalid(-2), at(-1), differing(-1)), "0 conflicting, 1 rejected, 1"),
], ids=["all rejected", "rejected and disagreeing duplicates"])
def test_nothing_usable_is_a_failure(db, candles, summary):
    lease, before = seeded(db)
    assert write(db, lease, *candles).no_usable_candle
    assert_unhealthy(db, before, summary)
    assert len(stored(db)) == 1 and issues(db)


def test_every_kind_at_once(db):
    lease, before = seeded(db)
    write(db, lease, at(-2))
    result = write(db, lease, at(-3), differing(-2), at(-1), invalid(0))
    assert result == StoreResult(inserted=1, already_stored=1, conflicts_with_stored=1, rejected_recorded=1)
    assert_healthy(db, before, T0 - H)  # not the rejected slot at T0


@pytest.mark.parametrize("candles", [(), (at(1),)], ids=["empty", "forming only"])
def test_no_data_is_a_success_that_does_not_advance(db, candles):
    lease, before = seeded(db)
    assert batch(*candles).accepted == ()
    assert write(db, lease, *candles) == StoreResult()
    assert_healthy(db, before, T0 - 3 * H)


def test_progress_never_moves_backwards(db):
    lease = take(db)
    write(db, lease, at(0))
    write(db, lease, at(-5))
    assert state(db).newest_open_time_ms == T0


def test_exact_decimals_survive(db):
    lease = take(db)
    exact = at(0, volume=D("12345678901234567890.123456789012345678"))
    write(db, lease, exact)
    write(db, lease, at(0, volume=D("0.000000000000000001")))
    with Session(db) as s:
        assert s.scalar(select(CandleRow.volume)) == exact.volume
    (issue,) = issues(db)
    assert issue.proposed_values[0]["volume"] == "0.000000000000000001"
    assert issue.stored_values["volume"] == "12345678901234567890.123456789012345678"


# --- series ---

def test_series_is_required(db):
    with pytest.raises(TypeError, match="series"):
        store_batch_fenced(db, take(db), batch(at(0)))


@pytest.mark.parametrize("stray", [
    at(0, symbol="ETHUSDT"), at(-1, symbol="ETHUSDT", high=D("1")),
    at(0, timeframe=Timeframe.M1), at(0, exchange=Exchange.BYBIT),
], ids=["accepted", "rejected", "timeframe", "exchange"])
def test_a_candle_of_another_series_refuses_the_whole_batch(db, stray):
    lease = take(db)
    with pytest.raises(ValueError, match="series"):
        write(db, lease, at(-2), stray)
    assert counts(db) == (0, 0) and state(db) is None


def test_a_disagreeing_duplicate_of_another_series_is_refused(db):
    with pytest.raises(ValueError, match="series"):
        write(db, take(db), at(0, symbol="ETHUSDT"), at(0, symbol="ETHUSDT", close=D("106")))


@pytest.mark.parametrize(("series", "error"), [
    (("binance", "BTCUSDT", Timeframe.H1), TypeError), ((Exchange.BINANCE, "BTCUSDT", "1h"), TypeError),
    ((Exchange.BINANCE, "btc/usdt", Timeframe.H1), ValueError),
])
def test_a_malformed_series_is_refused(db, series, error):
    with pytest.raises(error):
        record_sync_failure_fenced(db, take(db), series, RuntimeError())
    assert state(db) is None


# --- failure recording ---

def test_a_failure_leaves_progress_and_last_success_alone(db):
    lease = take(db)
    write(db, lease, at(0))
    before = state(db)
    record_sync_failure_fenced(db, lease, SERIES, ProviderUnavailable("gave up", endpoint="/api/v3/klines"))
    after = state(db)
    assert (after.newest_open_time_ms, after.last_success_at) == (T0, before.last_success_at)
    assert (after.consecutive_failures, after.last_error) == (1, "ProviderUnavailable at /api/v3/klines")
    assert as_utc(after.last_attempt_at) > as_utc(before.last_attempt_at)


def test_a_failure_before_any_success_creates_the_state(db):
    record_sync_failure_fenced(db, take(db), SERIES, TimeoutError())
    row = state(db)
    assert (row.newest_open_time_ms, row.last_success_at, row.consecutive_failures) == (None, None, 1)


@pytest.mark.parametrize("error", [
    RuntimeError("password=hunter2 postgresql://u:hunter2@host/db"),
    IntegrityError("INSERT INTO candles VALUES (:p)", {"p": "hunter2"}, Exception("hunter2")),
    ProviderUnavailable("https://host/path?signature=hunter2", endpoint="/api/v3/time?apiKey=hunter2"),
], ids=["unknown", "sql", "provider"])
def test_error_text_never_carries_messages_or_values(error):
    out = sync_error_text(error)
    assert out.startswith(type(error).__name__) and "hunter2" not in out and len(out) <= 500


def test_error_text_is_limited_to_500_characters():
    assert len(sync_error_text(ProviderUnavailable("x", endpoint="/" + "a" * 600))) == 500


def test_an_unknown_outcome_is_not_recorded_as_a_failure(db):
    with pytest.raises(TypeError):
        record_sync_failure_fenced(db, take(db), SERIES, CommitOutcomeUnknown("?"))
    assert state(db) is None


def test_a_stale_lease_records_nothing(db):
    lease = take(db)
    with db.begin() as c:
        c.execute(text("UPDATE worker_lease SET fencing_token = fencing_token + 1"))
    for call in (lambda: write(db, lease, at(0)), lambda: record_sync_failure_fenced(db, lease, SERIES, OSError())):
        with pytest.raises(LeaseLost):
            call()
    assert counts(db) == (0, 0) and state(db) is None


# --- atomicity ---

@pytest.mark.parametrize("table", ["sync_state", "market_data_issues", "candles"])
def test_a_refused_write_to_any_table_stores_nothing(db, table):
    lease = take(db)
    with blocked(db, table, "INSERT"), pytest.raises(SQLAlchemyError):
        write(db, lease, at(0), invalid(-1))
    assert counts(db) == (0, 0) and state(db) is None


def test_a_refused_state_update_rolls_back_candles_and_issues(db):
    lease, before = seeded(db)
    with blocked(db, "sync_state", "UPDATE"), pytest.raises(SQLAlchemyError):
        write(db, lease, at(-1), invalid(0))
    assert counts(db) == (1, 0)
    assert state(db).newest_open_time_ms == before.newest_open_time_ms


def test_the_state_is_read_before_and_written_between_the_transaction_checks(stand_in):  # noqa: F811
    lease, _ = seeded(stand_in)
    sent = statements(stand_in)
    write(stand_in, lease, at(-1))
    marks = {"FROM sync_state": "read", "UPDATE sync_state": "update", "INSERT INTO candles": "candle",
             "if_assigned": "check"}
    assert [m for q in sent for k, m in marks.items() if k in q] == ["read", "candle", "check", "update", "check"]


# --- retry: logic only (the errors are fakes) ---

class FakeDriverError(Exception):
    def __init__(self, constraint, sqlstate="23505"):
        super().__init__("fake")
        self.sqlstate, self.diag = sqlstate, type("Diag", (), {"constraint_name": constraint})()


def failing_store(monkeypatch, constraint, *, times, sqlstate="23505"):
    """`store_batch` really writes, then fails the first `times` calls. Returns the list of calls."""
    calls = []

    def fake(s, b, *, now=None):
        calls.append(s)
        result = store_batch(s, b, now=now)
        if len(calls) <= times:
            raise IntegrityError("INSERT", {}, FakeDriverError(constraint, sqlstate))
        return result

    monkeypatch.setattr(lease_mod, "store_batch", fake)
    return calls


@pytest.mark.parametrize("constraint", ["pk_candles", "uq_market_data_issues_fingerprint"])
def test_a_recognised_conflict_is_retried_with_a_new_session(db, monkeypatch, constraint):
    lease = take(db)
    calls = failing_store(monkeypatch, constraint, times=2)
    assert write(db, lease, at(0), invalid(-1)) == StoreResult(inserted=1, rejected_recorded=1)
    assert len(calls) == 3 and len({id(s) for s in calls}) == 3
    assert [i.occurrences for i in issues(db)] == [1]  # rolled-back attempts counted nothing


@pytest.mark.parametrize(("constraint", "sqlstate"), [
    ("pk_sync_state", "23505"), ("ck_candles_revision_positive", "23514"), (None, "23505"), ("pk_candles", "23502")])
def test_other_integrity_errors_are_not_retried(db, monkeypatch, constraint, sqlstate):
    lease = take(db)
    calls = failing_store(monkeypatch, constraint, times=9, sqlstate=sqlstate)
    with pytest.raises(IntegrityError):
        write(db, lease, at(0))
    assert len(calls) == 1 and counts(db) == (0, 0)


def test_retries_stop_after_three_attempts(db, monkeypatch):
    lease = take(db)
    calls = failing_store(monkeypatch, "pk_candles", times=9)
    with pytest.raises(IntegrityError):
        write(db, lease, at(0))
    assert len(calls) == 3 and counts(db) == (0, 0) and state(db) is None


def test_a_lease_lost_between_attempts_ends_the_retries(db, monkeypatch):
    lease = take(db)
    calls = failing_store(monkeypatch, "pk_candles", times=9)
    real = lease_mod._is_retryable

    def take_over_then_answer(error):  # runs after the rollback, so the row lock is free again
        with db.begin() as c:
            c.execute(text("UPDATE worker_lease SET fencing_token = fencing_token + 1"))
        return real(error)

    monkeypatch.setattr(lease_mod, "_is_retryable", take_over_then_answer)
    with pytest.raises(LeaseLost):
        write(db, lease, at(0))
    assert len(calls) == 1 and counts(db) == (0, 0)


def test_an_unknown_commit_outcome_is_never_retried(stand_in, monkeypatch):  # noqa: F811
    lease = take(stand_in)
    opened = []

    @contextmanager
    def fails_at_commit(bind):
        with Session(bind) as s, s.begin():
            opened.append(s)
            yield s
            raise CommitOutcomeUnknown("cut")

    monkeypatch.setattr(lease_mod, "_transaction", fails_at_commit)
    with pytest.raises(CommitOutcomeUnknown):
        write(stand_in, lease, at(0))
    assert len(opened) == 1


# --- PostgreSQL only: real concurrent connections ---

def backend_pid(s) -> int:
    return s.scalar(select(func.pg_backend_pid()))


def wait_until_blocked(db, blocker: int, writers: list[int], outcome: list) -> None:
    """Return only once PostgreSQL says `blocker` is what the fenced writer's connection is waiting for."""
    deadline = time.monotonic() + 4  # inside the writer's 5 s lock timeout
    query = text("SELECT CAST(:blocker AS integer) = ANY(pg_blocking_pids(CAST(:writer AS integer)))")
    while time.monotonic() < deadline:
        if writers:  # the writer reports its backend before it tries to insert
            with db.connect() as c:
                if c.execute(query, {"blocker": blocker, "writer": writers[0]}).scalar_one():
                    return
        time.sleep(0.02)  # polling interval only: the loop proceeds on the query's answer, never on time
    raise AssertionError(f"fenced writer (backend {writers}) was never blocked by backend {blocker}; "
                         f"writer outcome so far: {outcome}")


def race(db, lease, mine, theirs, monkeypatch):
    """`theirs` is inserted but uncommitted while the fenced writer tries the same key; then it commits.
    Returns (the fenced result, the transaction id of every attempt)."""
    ids, writers, outcome, real = [], [], [], lease_mod._transaction_id

    def record(s, *, assign):
        value = real(s, assign=assign)
        if assign:
            ids.append(value)
            writers.append(backend_pid(s))
        return value

    def fenced():
        try:
            outcome.append(store_batch_fenced(db, lease, mine, series=SERIES))
        except Exception as exc:  # reported by the assertions in the main thread
            outcome.append(exc)

    monkeypatch.setattr(lease_mod, "_transaction_id", record)
    thread = threading.Thread(target=fenced)
    with Session(db) as other:
        store_batch(other, theirs)  # flushed, not committed
        blocker = backend_pid(other)  # same open transaction, so the same connection that holds the key
        thread.start()
        wait_until_blocked(db, blocker, writers, outcome)
        other.commit()
    thread.join(timeout=30)
    assert len(outcome) == 1 and isinstance(outcome[0], StoreResult), outcome
    return outcome[0], ids


@pytest.mark.parametrize(("theirs", "expected"), [
    (at(0, source="winner"), StoreResult(already_stored=1)),
    (at(0, source="winner", close=D("106")), StoreResult(conflicts_with_stored=1)),
], ids=["identical", "differing"])
def test_concurrent_candle_insert(engine, monkeypatch, theirs, expected):  # noqa: F811
    lease = take(engine)
    result, ids = race(engine, lease, batch(at(0, source="mine")), batch(theirs), monkeypatch)
    assert result == expected
    assert len(ids) == 2 and ids[0] != ids[1]  # a new transaction, not the failed one
    assert stored(engine) == [(T0, theirs.close)]
    assert state(engine).newest_open_time_ms == (T0 if expected.already_stored else None)
    if expected.conflicts_with_stored:
        (issue,) = issues(engine)
        assert issue.stored_values["source"] == "winner" and issue.proposed_values[0]["source"] == "mine"


def test_concurrent_issue_insert(engine, monkeypatch):  # noqa: F811
    lease = take(engine)
    result, ids = race(engine, lease, batch(invalid(0)), batch(invalid(0)), monkeypatch)
    assert result == StoreResult(rejected_recorded=1) and len(ids) == 2
    assert [i.occurrences for i in issues(engine)] == [2]


def test_real_conflicts_every_time_exhaust_the_retries(engine, monkeypatch):  # noqa: F811
    """Another writer takes one more of our slots on every attempt."""
    lease = take(engine)
    attempts, ids, errors, checked = [], [], [], []
    real_check = lease_mod._check

    def check(row, held, now):
        real_check(row, held, now)
        checked.append(held)

    def steal_a_slot(s, b, *, now=None):
        ids.append(lease_mod._transaction_id(s, assign=True))
        with engine.connect() as c:  # the attempt holds the lease row: nobody else can lock it
            free = c.execute(text("SELECT name FROM worker_lease WHERE name = :name FOR UPDATE SKIP LOCKED"),
                             {"name": lease.name}).all()
        assert free == []
        real_add_all = s.add_all

        def add_all(rows):
            with Session(engine) as other, other.begin():
                store_candles(other, [at(-len(attempts), source="winner")])
            attempts.append(True)
            real_add_all(rows)

        s.add_all = add_all
        try:
            return store_batch(s, b, now=now)
        except IntegrityError as exc:
            errors.append(exc)
            raise

    monkeypatch.setattr(lease_mod, "_check", check)
    monkeypatch.setattr(lease_mod, "store_batch", steal_a_slot)
    with pytest.raises(IntegrityError) as caught:
        write(engine, lease, at(-2), at(-1), at(0))
    assert [(e.orig.sqlstate, e.orig.diag.constraint_name) for e in errors] == [("23505", "pk_candles")] * 3
    assert caught.value is errors[-1]  # the third conflict itself propagates
    assert len(ids) == 3 and len(set(ids)) == 3  # three attempts, no fourth, each in a new transaction
    assert checked == [lease] * 3  # each attempt checked ownership; none got as far as the pre-commit check
    assert len(attempts) == 3 and counts(engine) == (3, 0) and state(engine) is None
    with Session(engine) as s:
        assert set(s.scalars(select(CandleRow.source))) == {"winner"}


def test_psycopg_names_the_constraint(engine):  # noqa: F811
    with Session(engine) as s, s.begin():
        store_candles(s, [at(0)])
    with pytest.raises(IntegrityError) as caught, Session(engine) as s, s.begin():
        s.add(CandleRow(exchange="binance", symbol="BTCUSDT", timeframe="1h", open_time_ms=T0, open=D(1), high=D(1),
                        low=D(1), close=D(1), volume=D(1), source="x", fetched_at=at(0).fetched_at, revision=1))
    assert lease_mod._is_retryable(caught.value)
