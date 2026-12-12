"""Shared PostgreSQL transaction handling for the network policy and deployment repositories (M2-C8e-3c).

Internal: not part of any public API. One short transaction (READ COMMITTED unless a read asks for REPEATABLE READ)
with transaction-local timeouts, the database clock, and the SQLSTATE classification of failures into fixed, secret-free
errors. COMMIT is only requested after every statement was flushed; from that moment any database failure is an
UnknownCommitOutcome. Nothing here retries.
"""
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime

from sqlalchemy import Engine, func, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from tradeplat.db import as_utc
from tradeplat.market_data.network_authorization_contract import (
    AuthorizationOperationError,
    DatabaseUnavailable,
    InternalSchemaMismatch,
    LockTimeout,
    OperationConflict,
    StatementTimeout,
    UnknownCommitOutcome,
)
from tradeplat.market_data.network_capabilities import ContractError

# The established short-transaction conventions of the request gate (a test pins these to the gate's own values).
LOCK_TIMEOUT_MS = 2_000
STATEMENT_TIMEOUT_MS = 5_000
IDLE_IN_TRANSACTION_TIMEOUT_MS = 10_000
ISOLATION_LEVELS = frozenset({"READ COMMITTED", "REPEATABLE READ"})  # nothing else is ever requested
_LOCK_STATES = frozenset({"55P03", "40P01", "40001"})  # lock timeout, deadlock, serialization: nothing was changed
_STATEMENT_STATE = "57014"
_UNIQUE_STATE = "23505"
_SCHEMA_CLASSES = ("22", "23", "42", "0A")  # data exception, integrity, undefined object or syntax, unsupported


def _sqlstate(exc: DBAPIError) -> str | None:
    state = getattr(exc.orig, "sqlstate", None) or getattr(exc.orig, "pgcode", None)
    return state if isinstance(state, str) else None


def classify(exc: DBAPIError, *, committing: bool) -> AuthorizationOperationError:
    """A database failure becomes ONE fixed, typed error. Never carries the driver text, SQL or a URL.
    Once COMMIT has been requested every failure is ambiguous (the server may have committed): UnknownCommitOutcome."""
    if committing:
        return UnknownCommitOutcome()
    state = _sqlstate(exc)
    if state in _LOCK_STATES:
        return LockTimeout()
    if state == _STATEMENT_STATE:
        return StatementTimeout()
    if state == _UNIQUE_STATE:
        return OperationConflict()
    if state is not None and state.startswith(_SCHEMA_CLASSES):
        return InternalSchemaMismatch()
    return DatabaseUnavailable()  # connection failures, shutdowns, idle-transaction timeout, anything unrecognised


@contextmanager
def short_txn(engine: Engine, *, read_only: bool = False,
              isolation: str = "READ COMMITTED") -> Iterator[Session]:
    """One short transaction, READ COMMITTED unless a read asks for REPEATABLE READ (one snapshot for all its reads).
    COMMIT is only sent after everything was flushed; a DBAPI error from that moment on is an unknown outcome.
    Nothing is retried here. The level is set before the transaction starts; the first statement below only sets
    timeouts and the read-only flag, and no code relies on which statement takes the snapshot (every later read
    shares it)."""
    if not isinstance(isolation, str) or isolation not in ISOLATION_LEVELS:
        raise ContractError("unsupported isolation level")  # before any database access
    committing = False
    try:
        with Session(engine.execution_options(isolation_level=isolation)) as s, s.begin():
            s.execute(
                text("SELECT set_config('lock_timeout', :lock, true), set_config('statement_timeout', :stmt, true), "
                     "set_config('idle_in_transaction_session_timeout', :idle, true), "
                     "set_config('transaction_read_only', :ro, true)"),
                {"lock": f"{LOCK_TIMEOUT_MS}ms", "stmt": f"{STATEMENT_TIMEOUT_MS}ms",
                 "idle": f"{IDLE_IN_TRANSACTION_TIMEOUT_MS}ms", "ro": "on" if read_only else "off"})
            yield s
            s.flush()
            committing = True  # leaving the block now sends COMMIT
    except DBAPIError as exc:
        raise classify(exc, committing=committing) from exc


def db_now(s: Session) -> datetime:
    """The database clock now (after any lock would have been taken). Never the Python clock."""
    return as_utc(s.execute(select(func.clock_timestamp())).scalar_one())
