"""The PostgreSQL request gate (D-020 S6a): a `RequestGate` that keeps provider restrictions in `provider_state`.

PostgreSQL only. NOT connected to anything: no transport uses it (real-network transports are still refused), no
worker, no probe. The decisions are the pure functions in `provider_state.py`; this module only locks the row, reads it,
applies the decision, writes the result and commits.

Every call is one short, independent transaction: READ COMMITTED, explicit lock / statement / idle timeouts, the row
locked FOR UPDATE, and the time taken from the DATABASE clock AFTER the lock. No transaction is open while a request is
on the wire: `check` commits before it returns, so permission is only given for a marker that was saved.

One gate object is one SESSION with one holder id. A session that held the marker and finds it expired or taken is
ended for good (build a new gate, which gets a new id); an unknown COMMIT outcome ends it too. Unknown outcomes keep the
marker until it expires, so a new session waits out one marker lifetime. `finish` always ends the session.

NOT guaranteed (D-020): the check and the HTTP send are not atomic; a crash after a reply but before `record` commits
loses that restriction; a restored older database copy rewinds restrictions; there is no send-by guard yet.
"""
import logging
import math
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta
from enum import StrEnum
from typing import cast

from sqlalchemy import Engine, func, select, text
from sqlalchemy.exc import DBAPIError, InterfaceError, OperationalError
from sqlalchemy.orm import Session

from tradeplat.db import ProviderStateRow, as_utc
from tradeplat.market_data.provider_state import (
    ProviderState,
    SessionLost,
    authorize_request,
    record_restriction,
    require_state,
    validate_provider,
)
from tradeplat.market_data.provider_state import finish as apply_finish
from tradeplat.market_data.providers.base import (
    GateOutcome,
    ProviderError,
    ProviderGateUnavailable,
    RestrictionKind,
    RetryAfter,
)

log = logging.getLogger(__name__)

LOCK_TIMEOUT_MS = 2_000  # a check runs before every attempt inside the call's deadline: do not wait long
STATEMENT_TIMEOUT_MS = 5_000
IDLE_IN_TRANSACTION_TIMEOUT_MS = 10_000
MARKER_MARGIN_S = 30  # marker lifetime = the transport deadline + this
DEFAULT_PROVIDER = "binance_spot"


class FinishStatus(StrEnum):
    """What `finish` really achieved, readable afterwards from `PostgresRequestGate.finish_status` (the RequestGate
    protocol returns nothing, and is deliberately not widened here). Only RELEASED means a committed release."""
    NOT_FINISHED = "NOT_FINISHED"  # finish has not been called
    NOT_HELD = "NOT_HELD"  # this session never held the marker: nothing to release
    KEPT_UNKNOWN = "KEPT_UNKNOWN"  # the outcome was UNKNOWN: the marker stays until it expires, on purpose
    NOT_OWNED = "NOT_OWNED"  # the marker was no longer this session's (or had expired): nothing was changed
    RELEASED = "RELEASED"  # the marker was cleared (and strikes reset for SUCCESS with nothing active), COMMITTED
    FAILED = "FAILED"  # the database failed: NOT released, the marker stays until it expires


class CommitUnknown(RuntimeError):
    """The connection failed during COMMIT: the change may or may not be stored. Never retried here."""


@contextmanager
def _short_txn(engine: Engine) -> Iterator[Session]:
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
            raise CommitUnknown("the database failed during COMMIT: outcome unknown, not retried") from exc
        raise


def _utc(value: datetime | None) -> datetime | None:
    return None if value is None else as_utc(value)


def _state_of(row: ProviderStateRow) -> ProviderState:
    kind = row.last_restriction_kind
    return ProviderState(
        manual_block=bool(row.manual_block), ban_until=_utc(row.ban_until), cooldown_until=_utc(row.cooldown_until),
        strikes=row.strikes, last_kind=None if kind is None else RestrictionKind(kind),
        last_http_status=row.last_http_status, last_restriction_at=_utc(row.last_restriction_at),
        requested_wait_s=row.requested_wait_s, in_flight_holder=row.in_flight_holder,
        in_flight_epoch=row.in_flight_epoch, in_flight_until=_utc(row.in_flight_until))


def _store(row: ProviderStateRow, state: ProviderState, now: datetime) -> None:
    row.manual_block, row.ban_until, row.cooldown_until = state.manual_block, state.ban_until, state.cooldown_until
    row.strikes = state.strikes
    row.last_restriction_kind = None if state.last_kind is None else state.last_kind.value
    row.last_http_status, row.last_restriction_at = state.last_http_status, state.last_restriction_at
    row.requested_wait_s = state.requested_wait_s
    row.in_flight_holder, row.in_flight_epoch, row.in_flight_until = (
        state.in_flight_holder, state.in_flight_epoch, state.in_flight_until)
    row.updated_at = now


def _db_now(s: Session) -> datetime:
    """The database's clock NOW. `now()` would give the time the transaction began, before any lock wait."""
    now: datetime = s.execute(select(func.clock_timestamp())).scalar_one()
    return as_utc(now)


def _load(s: Session, provider: str) -> tuple[ProviderStateRow, ProviderState]:
    """Lock the row and read it from the database, never from the Session's cache. A missing row refuses."""
    row = s.scalar(select(ProviderStateRow).where(ProviderStateRow.provider == provider).with_for_update()
                   .execution_options(populate_existing=True))
    state = require_state(provider, None if row is None else _state_of(row))
    return cast(ProviderStateRow, row), state


class PostgresRequestGate:
    """A `RequestGate` backed by the `provider_state` row of one allowed provider. See the module docstring."""

    def __init__(self, engine: Engine, provider: str = DEFAULT_PROVIDER, *, deadline_s: float = 30.0,
                 holder_id: str | None = None) -> None:
        self._provider = validate_provider(provider)
        if engine.dialect.name != "postgresql":  # nothing connects here: only the dialect name is read
            raise ProviderGateUnavailable(
                f"the request gate needs PostgreSQL (row locks, database clock), not {engine.dialect.name}",
                request_sent=False)
        if not 0 < deadline_s <= 3_600:
            raise ValueError("deadline_s must be between 0 and 3600 seconds")
        holder = str(uuid.uuid4()) if holder_id is None else holder_id
        if not 0 < len(holder.strip()) <= 36:
            raise ValueError("holder_id needs 1-36 characters")
        self._engine = engine
        self._holder = holder
        self._ttl = timedelta(seconds=math.ceil(deadline_s) + MARKER_MARGIN_S)
        self._epoch: int | None = None  # set only after a marker acquisition was committed
        self._ended = False
        self._finish_status = FinishStatus.NOT_FINISHED
        self._finish_error: str | None = None

    @property
    def ended(self) -> bool:
        return self._ended

    @property
    def finish_status(self) -> FinishStatus:
        return self._finish_status

    @property
    def finish_error(self) -> str | None:
        """The class name of the database error that made `finish` FAILED (never a message or a value)."""
        return self._finish_error

    # --- RequestGate ---

    def check(self, path: str) -> None:
        if self._ended:
            raise SessionLost("this gate session has ended: build a new one", request_sent=False, endpoint=path)
        try:
            with _short_txn(self._engine) as s:
                row, state = _load(s, self._provider)
                now = _db_now(s)
                try:
                    new = authorize_request(state, self._holder, self._epoch, now, self._ttl)
                except SessionLost:
                    self._ended = True  # expired or displaced: it never resumes
                    raise
                _store(row, new, now)
                epoch = new.in_flight_epoch
        except ProviderError as exc:
            exc.request_sent = False  # raised before any send, whatever raised it
            exc.endpoint = exc.endpoint or path
            raise
        except CommitUnknown as exc:  # the marker may or may not be saved: this session can no longer vouch for it
            self._ended = True
            raise ProviderGateUnavailable("the marker could not be confirmed saved", request_sent=False,
                                          endpoint=path) from exc
        except Exception as exc:  # noqa: BLE001  (every database or unexpected failure fails closed)
            raise ProviderGateUnavailable(f"the request gate failed ({type(exc).__name__})", request_sent=False,
                                          endpoint=path) from exc
        self._epoch = epoch  # only now: the commit succeeded, so permission is given for a saved marker

    def record(self, kind: RestrictionKind, http_status: int, retry_after: RetryAfter) -> None:
        """Save a restriction. Needs no marker ownership, works after the marker expired, only ever extends."""
        try:
            with _short_txn(self._engine) as s:
                row, state = _load(s, self._provider)
                now = _db_now(s)
                _store(row, record_restriction(state, kind, http_status, retry_after, now), now)
        except Exception as exc:  # noqa: BLE001  (a restriction that cannot be saved must stop all requests)
            self._ended = True
            raise ProviderGateUnavailable(f"a restriction could not be saved ({type(exc).__name__})",
                                          request_sent=True) from exc

    def finish(self, outcome: GateOutcome) -> None:
        """End this session. SUCCESS and FAILED clear the marker only if it is still ours and live; SUCCESS also resets
        strikes when nothing is active. UNKNOWN keeps the marker until it expires. A database failure is logged, not
        raised: it leaves the marker in place, which only delays (fails closed) and must not mask the caller's error.
        What happened is readable afterwards in `finish_status`: only RELEASED is a committed release."""
        epoch, self._ended = self._epoch, True
        if epoch is None:
            self._finish_status = FinishStatus.NOT_HELD
            return
        if outcome is GateOutcome.UNKNOWN:
            self._finish_status = FinishStatus.KEPT_UNKNOWN
            return
        try:
            with _short_txn(self._engine) as s:
                row, state = _load(s, self._provider)
                now = _db_now(s)
                new = apply_finish(state, self._holder, epoch, outcome, now)
                changed = new != state
                if changed:
                    _store(row, new, now)
        except Exception as exc:  # noqa: BLE001
            self._finish_status, self._finish_error = FinishStatus.FAILED, type(exc).__name__
            log.warning("provider gate finish FAILED (%s): the marker was NOT released and stays until it expires",
                        type(exc).__name__)
            return
        if changed:
            self._finish_status = FinishStatus.RELEASED  # only after the COMMIT succeeded
        else:
            self._finish_status = FinishStatus.NOT_OWNED
            log.warning("provider gate finish changed nothing: the marker is not this session's, or expired")
