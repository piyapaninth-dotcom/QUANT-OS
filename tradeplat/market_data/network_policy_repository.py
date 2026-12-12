"""PostgreSQL repository for immutable network policy snapshots (M2-C8e-3b): register, read, reconcile.

A registration stores the exact canonical bytes under their SHA-256 and writes one audit entry in the SAME transaction.
It never activates anything and grants no network access. Registering the same policy again is idempotent (nothing is
written, no second audit entry); a stored row that disagrees with the reference is CorruptHistory, never overwritten.

What `created=False` and FOUND mean: matching persisted state exists. They do not prove which invocation wrote it.
The audit table is ordinary application evidence: it has no append-only database triggers, so it is not tamper-proof.
"""
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import Engine, func, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from tradeplat.db import AuditLog, NetworkPolicySnapshotRow, as_utc
from tradeplat.market_data.network_authorization_contract import (
    AuthorizationOperationError,
    CorruptHistory,
    DatabaseUnavailable,
    Detail,
    InternalSchemaMismatch,
    LockTimeout,
    OperationConflict,
    PolicyRegisterRef,
    ReadCondition,
    Reconciled,
    ReconciliationResult,
    StatementTimeout,
    StoredSnapshot,
    UnknownCommitOutcome,
    UnsupportedBackend,
    reconcile,
    snapshot_of,
    validate_operator,
    validate_policy_hash,
    validate_reason,
    verify_snapshot,
)

# The established short-transaction conventions of the request gate (a test pins these to the gate's own values).
LOCK_TIMEOUT_MS = 2_000
STATEMENT_TIMEOUT_MS = 5_000
IDLE_IN_TRANSACTION_TIMEOUT_MS = 10_000
AUDIT_ACTION = "network_policy_registered"

_LOCK_STATES = frozenset({"55P03", "40P01", "40001"})  # lock timeout, deadlock, serialization: nothing was changed
_STATEMENT_STATE = "57014"
_UNIQUE_STATE = "23505"
_SCHEMA_CLASSES = ("22", "23", "42", "0A")  # data exception, integrity, undefined object or syntax, unsupported


@dataclass(frozen=True)
class PolicyRecord:
    snapshot: StoredSnapshot
    created_at: datetime  # aware UTC, exactly as stored


@dataclass(frozen=True)
class PolicyRegistration:
    record: PolicyRecord
    created: bool  # False: matching state already existed (NOT proof of who wrote it)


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
def _txn(engine: Engine, *, read_only: bool = False) -> Iterator[Session]:
    """One short READ COMMITTED transaction. COMMIT is only sent after everything was flushed; a DBAPI error from that
    moment on is an unknown outcome. Nothing is retried here."""
    committing = False
    try:
        with Session(engine.execution_options(isolation_level="READ COMMITTED")) as s, s.begin():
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


def _db_now(s: Session) -> datetime:
    """The database clock now (after any lock would have been taken). Never the Python clock."""
    return as_utc(s.execute(select(func.clock_timestamp())).scalar_one())


def _record(row: NetworkPolicySnapshotRow) -> PolicyRecord:
    """A stored row as a verified record. Any malformed or inconsistent row is CorruptHistory."""
    if not isinstance(row.created_at, datetime) or row.created_at.utcoffset() is None:
        raise CorruptHistory()
    snapshot = StoredSnapshot(row.policy_hash, row.capability, bytes(row.canonical_policy), row.max_lifetime_s)
    verify_snapshot(snapshot)  # hash of the bytes, canonical form, schema version, capability and lifetime agree
    return PolicyRecord(snapshot, as_utc(row.created_at))


def _fetch(s: Session, policy_hash: str) -> PolicyRecord | None:
    row = s.scalar(select(NetworkPolicySnapshotRow).where(NetworkPolicySnapshotRow.policy_hash == policy_hash)
                   .execution_options(populate_existing=True))
    return None if row is None else _record(row)


class NetworkPolicyRepository:
    """Register, read and reconcile policy snapshots. PostgreSQL only; no Session or Connection is ever handed out."""

    def __init__(self, engine: Engine) -> None:
        if not isinstance(engine, Engine) or engine.dialect.name != "postgresql":
            raise UnsupportedBackend()
        self._engine = engine

    def register_policy(self, ref: PolicyRegisterRef, operator: str, reason: str) -> PolicyRegistration:
        """Store the snapshot of `ref` (or confirm that exactly this snapshot is already stored). Validation happens
        before any database access. Returns only after COMMIT; an uncertain commit raises UnknownCommitOutcome carrying
        `ref` for read-only reconciliation, and is never retried here."""
        wanted = snapshot_of(ref)  # capability and lifetime come from the decoded bytes only
        actor, why = validate_operator(operator), validate_reason(reason)
        try:
            with _txn(self._engine) as s:
                now = _db_now(s)
                inserted = s.execute(
                    pg_insert(NetworkPolicySnapshotRow)
                    .values(policy_hash=wanted.policy_hash, capability=wanted.capability,
                            canonical_policy=wanted.canonical_policy, max_lifetime_s=wanted.max_lifetime_s,
                            created_at=now)
                    .on_conflict_do_nothing(index_elements=["policy_hash"])
                    .returning(NetworkPolicySnapshotRow.policy_hash)).first() is not None
                if inserted:
                    s.add(AuditLog(at=now, actor=actor, action=AUDIT_ACTION,
                                   detail={"policy_hash": wanted.policy_hash, "capability": wanted.capability,
                                           "reason": why}))
                    record = PolicyRecord(wanted, now)
                else:
                    stored = _fetch(s, wanted.policy_hash)  # a conflict is never success until read back and compared
                    if stored is None or stored.snapshot != wanted:
                        raise CorruptHistory()
                    record = stored
        except UnknownCommitOutcome as exc:
            raise exc.with_ref(ref) from exc.__cause__
        return PolicyRegistration(record, created=inserted)

    def read_policy_status(self, policy_hash: str) -> PolicyRecord | None:
        """The verified stored policy, or None when absent. Read-only; changes nothing."""
        wanted = validate_policy_hash(policy_hash)
        with _txn(self._engine, read_only=True) as s:
            return _fetch(s, wanted)

    def reconcile_policy_registration(self, ref: PolicyRegisterRef) -> ReconciliationResult:
        """Read-only classification of a registration whose outcome may be unknown. FOUND means matching state exists;
        NOT_FOUND means a successful read saw no row (a commit still in flight could appear later); INDETERMINATE means
        the outcome cannot be established. No retry and no write."""
        wanted = snapshot_of(ref)
        try:
            with _txn(self._engine, read_only=True) as s:
                stored = _fetch(s, wanted.policy_hash)
        except CorruptHistory:
            return ReconciliationResult(Reconciled.INDETERMINATE, Detail.CORRUPT)
        except (DatabaseUnavailable, LockTimeout, StatementTimeout, UnknownCommitOutcome):
            return reconcile(ref, (), ReadCondition.DATABASE_UNAVAILABLE)
        return reconcile(ref, () if stored is None else (stored.snapshot,))
