"""PostgreSQL repository for network deployment identities (M2-C8e-3c): provision, rotate, status, reconcile.

A deployment identity is an immutable generation row. Provisioning creates generation 1 once; a rotation inserts the
next generation (never an update or delete) and makes every authorization that names an older identity unusable,
because the verifier compares against the HIGHEST generation. Nothing here creates, renews or revokes an authorization.

Locking: provisioning and rotation lock the provider_state rows of all three capability providers, as three separate
SELECT ... FOR UPDATE statements in the fixed order LOCK_ORDER, BEFORE reading any deployment row or the clock. The
generation is allocated only under those locks. A request that locked its own capability row first still commits its
marker under the old identity (that cannot be recalled); one that locks after the rotation committed must read the new
highest generation in a NEW statement. Deadlock freedom is argued from the lock graph, not proven: the PostgreSQL
concurrency tests are a separate slice.

Each new row writes one audit_log row in the same transaction (application evidence: the audit table has no append-only
triggers, so it is not tamper-proof). An idempotent repeat writes nothing. A matching row proves that matching state
exists, not which invocation or operator wrote it: the operator string is caller-asserted, not authenticated.
"""
from dataclasses import dataclass

from sqlalchemy import Engine, func, insert, select, text
from sqlalchemy.orm import Session

from tradeplat.db import AuditLog, NetworkDeploymentRow, as_utc
from tradeplat.market_data._network_repository_txn import db_now, short_txn
from tradeplat.market_data.network_authorization_contract import (
    CorruptHistory,
    DatabaseUnavailable,
    DeploymentRef,
    Detail,
    InternalSchemaMismatch,
    LockTimeout,
    MissingDeployment,
    OperationConflict,
    OperationKind,
    ReadCondition,
    Reconciled,
    ReconciliationResult,
    StatementTimeout,
    StoredDeployment,
    UnknownCommitOutcome,
    UnsupportedBackend,
    check_deployments,
    reconcile,
    require_confirmation,
)
from tradeplat.market_data.network_capabilities import MAX_INT, ContractError

# Hard-coded (sorted provider-name) order. Not the legacy gate's allowlist or loader: the legacy gate stays
# restricted to binance_spot and is not touched.
LOCK_ORDER = ("binance_spot", "binance_ws_notify", "coingecko_rest_metadata")
AUDIT_PROVISIONED = "network_deployment_provisioned"
AUDIT_ROTATED = "network_deployment_rotated"


@dataclass(frozen=True)
class DeploymentResult:
    deployment: StoredDeployment
    created: bool  # False: matching state already existed (NOT proof of who wrote it)
    is_highest: bool  # False: a later generation has superseded this deployment


@dataclass(frozen=True)
class DeploymentStatus:
    highest: StoredDeployment | None
    count: int


@dataclass(frozen=True)
class DeploymentReconciliation:
    result: ReconciliationResult
    is_highest: bool | None  # None unless the deployment was FOUND; taken from the same statement as the row


def _stored(row: NetworkDeploymentRow) -> StoredDeployment:
    """A stored row as a verified fact. A malformed or naive value is CorruptHistory (never converted silently)."""
    created = row.created_at
    if getattr(created, "utcoffset", None) is not None and created.utcoffset() is not None:
        created = as_utc(created)
    return StoredDeployment(row.generation, row.deployment_id, row.provisioned_by, row.reason, created)


def _lock_provider_rows(s: Session) -> None:
    """All three capability provider rows, one statement each, in LOCK_ORDER. A missing row refuses: it is seeded by the
    migrations, so its absence is a schema mismatch, and it is never created here."""
    for name in LOCK_ORDER:
        if s.execute(text("SELECT provider FROM provider_state WHERE provider = :name FOR UPDATE"),
                     {"name": name}).first() is None:
            raise InternalSchemaMismatch()


def _plan(ref: DeploymentRef, rows: tuple[StoredDeployment, ...]) -> StoredDeployment | int:
    """The decision under the locks: an existing matching row, or the generation to insert. Anything else is refused."""
    rows = check_deployments(rows)
    existing = next((r for r in rows if r.deployment_id == ref.deployment_id), None)
    if existing is not None:
        if reconcile(ref, (existing,)).state is Reconciled.FOUND:
            return existing
        raise OperationConflict()  # same identity, different operator, reason or generation, or the wrong kind
    if ref.kind is OperationKind.DEPLOYMENT_PROVISION:
        if rows:
            raise OperationConflict()  # initial provisioning only: a later identity must be a rotation
        return 1
    if not rows:
        raise MissingDeployment()  # a rotation is not initial provisioning
    following = rows[-1].generation + 1
    if following > MAX_INT or ref.intended_generation not in (None, following):
        raise OperationConflict()  # stale caller view (compare-and-set) or generation space exhausted
    return following


class NetworkDeploymentRepository:
    """Provision, rotate, read and reconcile deployment identities. PostgreSQL only; no Session or Connection is ever
    handed out, and nothing is retried."""

    def __init__(self, engine: Engine) -> None:
        if not isinstance(engine, Engine) or engine.dialect.name != "postgresql":
            raise UnsupportedBackend()
        self._engine = engine

    def provision_deployment(self, ref: DeploymentRef, confirm: str) -> DeploymentResult:
        """Create generation 1 when no deployment exists (or confirm that exactly this one already exists)."""
        return self._write(ref, confirm, OperationKind.DEPLOYMENT_PROVISION)

    def rotate_deployment(self, ref: DeploymentRef, confirm: str) -> DeploymentResult:
        """Insert the next generation for a new identity (or confirm that exactly this one already exists)."""
        return self._write(ref, confirm, OperationKind.DEPLOYMENT_ROTATE)

    def read_deployment_status(self) -> DeploymentStatus:
        """The highest generation and the number of generations, from ONE statement (one snapshot). Read-only."""
        total = select(func.count()).select_from(NetworkDeploymentRow).scalar_subquery()
        with short_txn(self._engine, read_only=True) as s:
            got = s.execute(select(NetworkDeploymentRow, total.label("n"))
                            .order_by(NetworkDeploymentRow.generation.desc()).limit(1)
                            .execution_options(populate_existing=True)).first()
            return DeploymentStatus(None, 0) if got is None else DeploymentStatus(_stored(got[0]), int(got[1]))

    def reconcile_deployment_operation(self, ref: DeploymentRef) -> DeploymentReconciliation:
        """Read-only classification of an operation whose outcome may be unknown. The row and the highest generation
        come from one statement, so is_highest is never based on two different snapshots. No retry and no write."""
        if not isinstance(ref, DeploymentRef):
            raise ContractError("a deployment reference is required")
        highest = select(func.max(NetworkDeploymentRow.generation)).scalar_subquery()
        try:
            with short_txn(self._engine, read_only=True) as s:
                got = s.execute(select(NetworkDeploymentRow, highest.label("highest"))
                                .where(NetworkDeploymentRow.deployment_id == ref.deployment_id)
                                .execution_options(populate_existing=True)).all()
                if len(got) > 1:
                    raise CorruptHistory()
                stored = _stored(got[0][0]) if got else None
                top = got[0][1] if got else None
                if stored is not None and (not isinstance(top, int) or top < stored.generation):
                    raise CorruptHistory()
        except CorruptHistory:
            return DeploymentReconciliation(ReconciliationResult(Reconciled.INDETERMINATE, Detail.CORRUPT), None)
        except (DatabaseUnavailable, LockTimeout, StatementTimeout, UnknownCommitOutcome):
            return DeploymentReconciliation(reconcile(ref, (), ReadCondition.DATABASE_UNAVAILABLE), None)
        result = reconcile(ref, () if stored is None else (stored,))
        found = result.state is Reconciled.FOUND and stored is not None
        return DeploymentReconciliation(result, (stored.generation == top) if found and stored else None)

    def _write(self, ref: DeploymentRef, confirm: str, kind: OperationKind) -> DeploymentResult:
        if not isinstance(ref, DeploymentRef) or ref.kind is not kind:
            raise ContractError("the reference does not match this operation")
        require_confirmation(ref, confirm)  # exact, case-sensitive; nothing touches the database before this
        try:
            with short_txn(self._engine) as s:
                _lock_provider_rows(s)  # all three locks first
                rows = tuple(_stored(r) for r in s.scalars(
                    select(NetworkDeploymentRow).order_by(NetworkDeploymentRow.generation)
                    .execution_options(populate_existing=True)))
                now = db_now(s)  # the database clock, after the locks
                plan = _plan(ref, rows)
                if isinstance(plan, StoredDeployment):
                    return DeploymentResult(plan, False, plan.generation == rows[-1].generation)
                s.execute(insert(NetworkDeploymentRow).values(
                    generation=plan, deployment_id=ref.deployment_id, provisioned_by=ref.operator,
                    reason=ref.reason, created_at=now))
                provision = kind is OperationKind.DEPLOYMENT_PROVISION
                s.add(AuditLog(at=now, actor=ref.operator, action=AUDIT_PROVISIONED if provision else AUDIT_ROTATED,
                               detail={"generation": plan, "deployment_id": ref.deployment_id,
                                       "operation": "PROVISION" if provision else "ROTATE", "reason": ref.reason}))
                return DeploymentResult(StoredDeployment(plan, ref.deployment_id, ref.operator, ref.reason, now),
                                        True, True)
        except UnknownCommitOutcome as exc:
            raise exc.with_ref(ref) from exc.__cause__
