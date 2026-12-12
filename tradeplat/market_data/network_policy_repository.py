"""PostgreSQL repository for immutable network policy snapshots (M2-C8e-3b): register, read, reconcile.

A registration stores the exact canonical bytes under their SHA-256 and writes one audit entry in the SAME transaction.
It never activates anything and grants no network access. Registering the same policy again is idempotent (nothing is
written, no second audit entry); a stored row that disagrees with the reference is CorruptHistory, never overwritten.

What `created=False` and FOUND mean: matching persisted state exists. They do not prove which invocation wrote it.
The audit table is ordinary application evidence: it has no append-only database triggers, so it is not tamper-proof.
"""
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import Engine, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from tradeplat.db import AuditLog, NetworkPolicySnapshotRow, as_utc
from tradeplat.market_data._network_repository_txn import db_now as _db_now
from tradeplat.market_data._network_repository_txn import short_txn as _txn
from tradeplat.market_data.network_authorization_contract import (
    CorruptHistory,
    DatabaseUnavailable,
    Detail,
    LockTimeout,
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

AUDIT_ACTION = "network_policy_registered"


@dataclass(frozen=True)
class PolicyRecord:
    snapshot: StoredSnapshot
    created_at: datetime  # aware UTC, exactly as stored


@dataclass(frozen=True)
class PolicyRegistration:
    record: PolicyRecord
    created: bool  # False: matching state already existed (NOT proof of who wrote it)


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
