"""The single-worker lease and its fenced write (D-017). PostgreSQL only.

One row in `worker_lease` says who may write. A holder must renew it before it expires; every takeover raises the
`fencing_token`, so an older holder is recognised and refused. Time is the DATABASE's clock, read after the row lock.

TRANSACTION OWNERSHIP: no public function takes or returns a Session or Connection. This module opens the
transaction, locks the lease row, runs the write and alone commits or rolls back. A successor needs the same row lock,
so a write that passed the check cannot commit after someone else has taken over.

Inside the write, `Session.commit()` is refused before anything is sent. Before the real commit the guard also checks
that PostgreSQL is still in the SAME transaction it locked the row in, and re-reads the row from the database.
UNSUPPORTED (misuse by our own code): raw `COMMIT`/`ROLLBACK` SQL or `Session.connection().commit()` inside the write.
These are detected at the end, but whatever they already committed STAYS and cannot be undone.

What is NOT covered: a commit may land slightly after `expires_at` (but before any successor can acquire); code that
writes through its own session, or imports the private `_guard`, is not fenced; a database restored to an older copy
rewinds the token; PostgreSQL 16 has no limit on the length of a whole transaction.

Failures: `LeaseLost` means stop writing and exit. A database error (for example a lock timeout) says nothing about
ownership; this module has committed nothing, but if the write broke the rule above and committed by itself, that data
is stored whatever error follows. `CommitOutcomeUnknown` means the write may or may not be stored: nothing here
retries it.

The one automatic retry (D-018): a duplicate candle or issue key from another writer rolls the attempt back, and the
batch is stored again in a new fenced transaction, at most MAX_ATTEMPTS times in all.
"""
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from enum import StrEnum

from sqlalchemy import Engine, String, cast, event, func, select, text
from sqlalchemy.exc import DBAPIError, IntegrityError, InterfaceError, OperationalError
from sqlalchemy.orm import Session

from tradeplat.db import WorkerLeaseRow, utcnow
from tradeplat.market_data.repository import (
    Series,
    StoreResult,
    apply_batch_to_sync_state,
    apply_failure_to_sync_state,
    check_series,
    read_sync_state,
    store_batch,
)
from tradeplat.market_data.validation import BatchResult

MARKET_SYNC = "market_sync"  # the one lease row, inserted by migration 0003
TTL = timedelta(seconds=60)
RENEW_EVERY = timedelta(seconds=15)  # target for the future worker loop; nothing here renews by itself
LOCK_TIMEOUT_MS = 5_000
STATEMENT_TIMEOUT_MS = 10_000
IDLE_IN_TRANSACTION_TIMEOUT_MS = 15_000
_LOCK_NOT_AVAILABLE = "55P03"  # PostgreSQL SQLSTATE raised when lock_timeout expires
_UNIQUE_VIOLATION = "23505"
MAX_ATTEMPTS = 3  # including the first
RETRYABLE_CONSTRAINTS = frozenset({"pk_candles", "uq_market_data_issues_fingerprint"})


@dataclass(frozen=True)
class Lease:
    name: str
    holder_id: str
    fencing_token: int
    expires_at: datetime  # database time; information only, every operation re-checks the row


class AcquireRefusal(StrEnum):
    HELD_BY_OTHER = "HELD_BY_OTHER"  # an unexpired lease exists (also if it is this holder's own)
    LOCK_TIMEOUT = "LOCK_TIMEOUT"  # the row stayed locked, e.g. a write is in progress


class LeaseLost(RuntimeError):
    """Not the holder any more: wrong holder, wrong token or expired. Nothing was committed."""


class LeaseRowMissing(RuntimeError):
    """The lease row is gone. It is never recreated here: that would restart the fencing token."""


class LeaseBackendError(RuntimeError):
    """The database is not PostgreSQL, so row locks and the database clock are not available."""


class CommitOutcomeUnknown(RuntimeError):
    """The connection failed during COMMIT: the change may or may not have been stored."""


class FenceViolation(RuntimeError):
    """The write tried to control the transaction. What is still uncommitted is rolled back; a raw or
    connection-level COMMIT that already happened cannot be undone."""


# --- the transaction (private: the only code that begins, commits or rolls back) ---

@contextmanager
def _transaction(engine: Engine) -> Iterator[Session]:
    if engine.dialect.name != "postgresql":
        raise LeaseBackendError(f"the worker lease needs PostgreSQL, not {engine.dialect.name}")
    committing = False
    try:
        # READ COMMITTED is forced: in autocommit mode the row lock would be released after one statement.
        with Session(engine.execution_options(isolation_level="READ COMMITTED")) as s, s.begin():
            s.execute(
                text("SELECT set_config('lock_timeout', :lock, true), set_config('statement_timeout', :stmt, true), "
                     "set_config('idle_in_transaction_session_timeout', :idle, true)"),
                {"lock": f"{LOCK_TIMEOUT_MS}ms", "stmt": f"{STATEMENT_TIMEOUT_MS}ms",
                 "idle": f"{IDLE_IN_TRANSACTION_TIMEOUT_MS}ms"})
            yield s
            s.flush()
            committing = True  # leaving the block now sends COMMIT
    except DBAPIError as exc:
        if committing and (exc.connection_invalidated or isinstance(exc, (OperationalError, InterfaceError))):
            raise CommitOutcomeUnknown("the database failed during COMMIT: outcome unknown, not retried") from exc
        raise


def _locked_row(s: Session, name: str) -> WorkerLeaseRow:
    """Lock the row and read it from the database, never from the Session's cache. Flush pending changes first."""
    row = s.scalar(select(WorkerLeaseRow).where(WorkerLeaseRow.name == name).with_for_update()
                   .execution_options(populate_existing=True))
    if row is None:
        raise LeaseRowMissing(f"no worker_lease row named {name!r}: refusing to continue")
    return row


def _db_now(s: Session) -> datetime:
    """The database's clock NOW. `now()` would give the time the transaction began, before any lock wait."""
    now: datetime = s.execute(select(func.clock_timestamp())).scalar_one()
    return now


def _owns(row: WorkerLeaseRow, lease: Lease) -> bool:
    return row.holder_id == lease.holder_id and row.fencing_token == lease.fencing_token


def _check(row: WorkerLeaseRow, lease: Lease, now: datetime) -> None:
    if not _owns(row, lease):
        raise LeaseLost(f"lease {lease.name!r} with token {lease.fencing_token} is no longer held by this worker")
    if row.expires_at is None or row.expires_at <= now:
        raise LeaseLost(f"lease {lease.name!r} with token {lease.fencing_token} has expired")


def _transaction_id(s: Session, *, assign: bool) -> str | None:
    """PostgreSQL's id of the current top-level transaction (savepoints do not change it; COMMIT or ROLLBACK end it).
    With `assign=False` a transaction that has no id yet answers None instead of being given one."""
    function = func.pg_current_xact_id() if assign else func.pg_current_xact_id_if_assigned()
    with s.no_autoflush:  # `execute` would otherwise send pending changes BEFORE we know which transaction this is
        value: str | None = s.execute(select(cast(function, String))).scalar_one()  # xid8 as text
    return value


def _require_same_transaction(s: Session, locked_in: str | None) -> None:
    if _transaction_id(s, assign=False) != locked_in:
        raise FenceViolation("the transaction that locked the lease has ended: anything it committed stays, "
                             "the rest is rolled back")


@contextmanager
def _refuse_commit(s: Session) -> Iterator[None]:
    """While active, `commit()` on THIS session raises before anything is sent to the database."""
    attempts: list[bool] = []

    def refuse(_session: Session) -> None:
        attempts.append(True)
        raise FenceViolation("commit() was called inside a fenced write: only the lease module commits")

    event.listen(s, "before_commit", refuse)
    try:
        yield
    finally:
        event.remove(s, "before_commit", refuse)
    if attempts:  # the code caught the refusal and carried on: still not acceptable
        raise FenceViolation("commit() was attempted inside a fenced write and the refusal was suppressed")


@contextmanager
def _guard(engine: Engine, lease: Lease) -> Iterator[Session]:
    """A transaction that holds the lease-row lock. Private: handing this Session out would lose the guarantee."""
    with _transaction(engine) as s:
        row = _locked_row(s, lease.name)
        _check(row, lease, _db_now(s))
        locked_in = _transaction_id(s, assign=True)
        with _refuse_commit(s):
            yield s
        _require_same_transaction(s, locked_in)  # BEFORE flushing: never send changes into another transaction
        s.flush()
        _require_same_transaction(s, locked_in)  # and before re-locking, which would start afresh
        row = _locked_row(s, lease.name)
        _check(row, lease, _db_now(s))  # expired while writing: roll everything back


# --- public operations ---

def acquire(
    engine: Engine, name: str, holder_id: str, *, label: str | None = None
) -> Lease | AcquireRefusal:
    """Take a free or expired lease. `holder_id` must be new for each process (for example `str(uuid4())`)."""
    if not 0 < len(name) <= 32 or not 0 < len(holder_id.strip()) <= 36 or (label is not None and len(label) > 64):
        raise ValueError("name needs 1-32 characters, holder_id 1-36, label at most 64")
    try:
        with _transaction(engine) as s:
            row = _locked_row(s, name)
            now = _db_now(s)
            if row.holder_id is not None and row.expires_at is not None and row.expires_at > now:
                return AcquireRefusal.HELD_BY_OTHER
            row.fencing_token += 1  # past the BIGINT maximum PostgreSQL raises, and nothing changes
            row.holder_id, row.holder_label = holder_id, label
            row.acquired_at = row.heartbeat_at = now
            row.expires_at = now + TTL
            lease = Lease(name, holder_id, row.fencing_token, row.expires_at)
    except OperationalError as exc:
        if getattr(exc.orig, "sqlstate", None) == _LOCK_NOT_AVAILABLE:
            return AcquireRefusal.LOCK_TIMEOUT
        raise
    return lease  # only after the commit succeeded


def renew(engine: Engine, lease: Lease) -> Lease:
    """Extend an unexpired lease that is still ours. An expired lease cannot be revived."""
    with _guard(engine, lease) as s:
        row = _locked_row(s, lease.name)
        now = _db_now(s)
        row.heartbeat_at, row.expires_at = now, now + TTL
        renewed = replace(lease, expires_at=row.expires_at)
    return renewed


def release(engine: Engine, lease: Lease) -> bool:
    """Give the lease up. False (and no change) if it is no longer ours; the token is kept either way."""
    with _transaction(engine) as s:
        row = _locked_row(s, lease.name)
        if not _owns(row, lease):
            return False
        row.holder_id = row.holder_label = None
        row.acquired_at = row.heartbeat_at = row.expires_at = None
    return True


def _is_retryable(error: IntegrityError) -> bool:
    """A unique violation on one of the two keys another writer can take first, as named by the driver (psycopg)."""
    constraint = getattr(getattr(error.orig, "diag", None), "constraint_name", None)
    return getattr(error.orig, "sqlstate", None) == _UNIQUE_VIOLATION and constraint in RETRYABLE_CONSTRAINTS


def store_batch_fenced(
    engine: Engine, lease: Lease, batch: BatchResult, *, series: Series, now: datetime | None = None
) -> StoreResult:
    """`repository.store_batch` plus the series' sync state, committed together and only while `lease` is held.

    A returned result is committed but not necessarily healthy: check `result.no_usable_candle`. In that case the
    failure is already counted, so do not also call `record_sync_failure_fenced`.

    Closure is still the caller's job (D-014, D-015): pass only what `normalize_batch` produced with a trusted time.
    """
    if not isinstance(batch, BatchResult):
        raise TypeError("batch must be a BatchResult from normalize_batch")
    check_series(series, batch)
    attempt = 1
    while True:
        at = now or utcnow()
        try:
            with _guard(engine, lease) as s:
                state = read_sync_state(s, series)  # before the writes: a query after them would flush early
                result = store_batch(s, batch, now=at)
                apply_batch_to_sync_state(s, series, state, result, at)
            return result
        except IntegrityError as exc:  # the guard has already rolled back and closed its session
            if attempt == MAX_ATTEMPTS or not _is_retryable(exc):
                raise
        attempt += 1


def record_sync_failure_fenced(engine: Engine, lease: Lease, series: Series, error: BaseException) -> None:
    """Count a failed cycle for `series`, in its own fenced transaction. Progress and last success are not touched.

    Call it only after the failed operation has rolled back. `CommitOutcomeUnknown` is refused: that write may have
    succeeded, and the next cycle will show what is stored.
    """
    if not isinstance(error, BaseException) or isinstance(error, CommitOutcomeUnknown):
        raise TypeError("error must be an exception from an operation that is known to have failed")
    check_series(series)
    with _guard(engine, lease) as s:
        apply_failure_to_sync_state(s, series, read_sync_state(s, series), error, utcnow())
