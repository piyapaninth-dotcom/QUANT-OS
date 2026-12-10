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
from collections import Counter
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Any

from sqlalchemy import Engine, String, cast, event, func, select, text
from sqlalchemy.exc import DBAPIError, IntegrityError, InterfaceError, OperationalError
from sqlalchemy.orm import Session

from tradeplat.db import MarketSymbolRow, TickerRow, WorkerLeaseRow, audit, utcnow
from tradeplat.market_data.metadata_policy import (
    Decision,
    Outcome,
    classify_symbol,
    classify_ticker,
    symbol_audit_payload,
)
from tradeplat.market_data.models import Exchange, SymbolInfo, Ticker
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


# --- symbol rules and tickers (M2-C5b) ---

MAX_METADATA_BATCH = 20  # the Binance adapter's own per-request cap (endpoints.MAX_SYMBOLS_PER_REQUEST)
AUDIT_ACTOR = "market_data"
SYMBOL_CHANGE_ACTION = "market_symbol_rules_changed"


class MetadataRefused(ValueError):
    """The whole batch was refused and nothing was written: an INVALID or AMBIGUOUS row, or a malformed batch."""


@dataclass(frozen=True)
class MetadataResult:
    inserted: int
    updated: int
    unchanged: int
    stale: int  # skipped, not stored


def _check_batch(items: Sequence[SymbolInfo] | Sequence[Ticker]) -> None:
    if not 1 <= len(items) <= MAX_METADATA_BATCH:
        raise MetadataRefused(f"a batch holds 1 to {MAX_METADATA_BATCH} records")
    if len({i.exchange for i in items}) != 1:
        raise MetadataRefused("a batch must come from one exchange")
    if len({i.symbol for i in items}) != len(items):
        raise MetadataRefused("the same symbol appears twice in one batch")


def _tally(decisions: list[Decision]) -> MetadataResult:
    bad = [d for d in decisions if d.outcome in (Outcome.INVALID, Outcome.AMBIGUOUS)]
    if bad:  # decided for the WHOLE batch before anything is written
        raise MetadataRefused("; ".join(f"{d.outcome.value}: {d.reason}" for d in bad))
    count = Counter(d.outcome for d in decisions)
    return MetadataResult(count[Outcome.NEW], count[Outcome.CHANGED], count[Outcome.UNCHANGED], count[Outcome.STALE])


def _stored_symbol(row: MarketSymbolRow | None) -> SymbolInfo | None:
    if row is None:
        return None
    return SymbolInfo(
        exchange=Exchange(row.exchange), symbol=row.symbol, base_asset=row.base_asset, quote_asset=row.quote_asset,
        is_trading=row.is_trading, tick_size=row.tick_size, step_size=row.step_size, min_qty=row.min_qty,
        max_qty=row.max_qty, min_notional=row.min_notional, source=row.source, fetched_at=_aware(row.fetched_at))


def _stored_ticker(row: TickerRow | None) -> Ticker | None:
    if row is None:
        return None
    return Ticker(
        exchange=Exchange(row.exchange), symbol=row.symbol, last_price=row.last_price, bid=row.bid, ask=row.ask,
        volume_24h=row.volume_24h, quote_volume_24h=row.quote_volume_24h,
        price_change_pct_24h=row.price_change_pct_24h, exchange_time_ms=row.exchange_time_ms,
        source=row.source, fetched_at=_aware(row.fetched_at))


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=UTC)  # SQLite hands times back without the UTC label


def _apply_symbols(s: Session, symbols: Sequence[SymbolInfo]) -> MetadataResult:
    """The write rules on any Session (so SQLite can test them). Fencing is store_symbols_fenced's job, not this one's.

    All decisions are made first; INVALID or AMBIGUOUS anywhere refuses the whole batch. A CHANGED row is updated and
    audited in the same transaction. Nothing is ever deleted: a delisted pair shows up as is_trading False.
    """
    _check_batch(symbols)
    rows = [s.get(MarketSymbolRow, (i.exchange.value, i.symbol)) for i in symbols]
    stored = [_stored_symbol(r) for r in rows]
    plan = [(i, r, o, classify_symbol(i, o)) for i, r, o in zip(symbols, rows, stored, strict=True)]
    result = _tally([d for *_, d in plan])
    for info, row, old, d in plan:
        if d.outcome is Outcome.NEW:
            s.add(MarketSymbolRow(**_symbol_values(info)))
        elif d.outcome is Outcome.CHANGED and row is not None and old is not None:
            audit(s, AUDIT_ACTOR, SYMBOL_CHANGE_ACTION, **symbol_audit_payload(info, old, d))
            for k, v in _symbol_values(info).items():
                setattr(row, k, v)
    return result


def _apply_tickers(s: Session, tickers: Sequence[Ticker]) -> MetadataResult:
    """Latest-snapshot upsert; same all-or-nothing rule. No history is kept and bid/ask are not executable quotes."""
    _check_batch(tickers)
    rows = [s.get(TickerRow, (t.exchange.value, t.symbol)) for t in tickers]
    plan = [(t, r, classify_ticker(t, _stored_ticker(r))) for t, r in zip(tickers, rows, strict=True)]
    result = _tally([d for _, _, d in plan])
    for t, row, d in plan:
        if d.outcome is Outcome.NEW:
            s.add(TickerRow(**_ticker_values(t)))
        elif d.outcome is Outcome.CHANGED and row is not None:
            for k, v in _ticker_values(t).items():
                setattr(row, k, v)
    return result


def _symbol_values(i: SymbolInfo) -> dict[str, Any]:
    return {"exchange": i.exchange.value, "symbol": i.symbol, "base_asset": i.base_asset, "quote_asset": i.quote_asset,
            "is_trading": i.is_trading, "tick_size": i.tick_size, "step_size": i.step_size, "min_qty": i.min_qty,
            "max_qty": i.max_qty, "min_notional": i.min_notional, "source": i.source, "fetched_at": i.fetched_at}


def _ticker_values(t: Ticker) -> dict[str, Any]:
    return {"exchange": t.exchange.value, "symbol": t.symbol, "last_price": t.last_price, "bid": t.bid, "ask": t.ask,
            "volume_24h": t.volume_24h, "quote_volume_24h": t.quote_volume_24h,
            "price_change_pct_24h": t.price_change_pct_24h, "exchange_time_ms": t.exchange_time_ms,
            "source": t.source, "fetched_at": t.fetched_at}


def store_symbols_fenced(engine: Engine, lease: Lease, symbols: Sequence[SymbolInfo]) -> MetadataResult:
    """One fenced transaction for already-parsed symbol rules (see `_apply_symbols`). Not retried: an unknown commit
    outcome raises CommitOutcomeUnknown and a later read-only look must settle it."""
    with _guard(engine, lease) as s:
        return _apply_symbols(s, symbols)


def store_tickers_fenced(engine: Engine, lease: Lease, tickers: Sequence[Ticker]) -> MetadataResult:
    """One fenced transaction for already-parsed 24h tickers (see `_apply_tickers`). Not retried."""
    with _guard(engine, lease) as s:
        return _apply_tickers(s, tickers)
