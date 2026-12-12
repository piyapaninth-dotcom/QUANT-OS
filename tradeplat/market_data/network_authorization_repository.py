"""PostgreSQL writers for network authorizations: activation (M2-C8e-4c) inserts one immutable authorization epoch,
revocation (M2-C8e-4d-B) inserts one immutable revocation event; each identifies the matching record when it already
exists.

What this is NOT: a permission. The result says what was persisted. Nothing here opens a network client, sends a
request, creates a gate or returns anything a request could present; the future request gate must re-verify everything
itself.

Transaction (one short READ COMMITTED transaction, no retry, no network, no waiting):
  lock the capability's provider_state row (the ONLY lock) -> database clock -> restriction -> key row -> highest
  authorization -> its revocation -> deployments -> policy snapshot -> pure plan_activation -> insert + audit (INSERT
  plans only) -> flush -> COMMIT -> result.
Every fact is read AFTER the lock. Activation, revocation, deployment rotation and restriction recording of one
capability all take that same row (rotation takes all three in a fixed order), so after the lock no authorization,
revocation, deployment or restriction fact can change until this transaction ends. Policy registration is the one
unlocked writer; it only adds rows, so a concurrent registration can at worst yield MissingPolicy. The epoch trigger of
migration 0007 is a backstop, not the concurrency mechanism. Deadlock freedom is argued from the lock graph, not proven.

Revocation is the same shape with fewer inputs: lock the same single provider_state row -> database clock -> the
epoch's authorization -> the highest epoch -> the epoch's REVOKE event -> pure plan_revocation -> insert + audit (INSERT
plans only). It needs no policy, deployment identity or restriction state, and never reads them: an expired, superseded
or rotated-away epoch can be revoked, and so can one under a manual block. It never clears a restriction and never
falls back to an older epoch. It is not an instant kill switch: under contention it can fail with LockTimeout and must
then be repeated by the operator, and a request that was already authorized cannot be recalled.

The audit row is application evidence in the same transaction (audit_log is not append-only, so not tamper-proof). The
operator string is caller-asserted, not authenticated. A matching record proves matching state, not which invocation or
operator wrote it.
"""
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import Engine, insert, select, text
from sqlalchemy.orm import Session

from tradeplat.db import (
    AuditLog,
    NetworkAuthorizationEventRow,
    NetworkAuthorizationRow,
    NetworkDeploymentRow,
    NetworkPolicySnapshotRow,
    as_utc,
)
from tradeplat.market_data._network_repository_txn import db_now, short_txn
from tradeplat.market_data.network_authorization_contract import (
    ActivationRef,
    CorruptHistory,
    IncompletePolicy,
    InternalSchemaMismatch,
    PlanKind,
    PolicyMismatch,
    RestrictionState,
    RevocationRef,
    StoredAuthorization,
    StoredDeployment,
    StoredRevocation,
    StoredSnapshot,
    UnknownCommitOutcome,
    UnsupportedBackend,
    WrongDeployment,
    plan_activation,
    plan_revocation,
    require_confirmation,
    state_key,
)
from tradeplat.market_data.network_capabilities import (
    CapabilityPolicy,
    ContractError,
    DeploymentIdentity,
    activation_readiness,
    policy_hash,
)
from tradeplat.market_data.provider_state import ProviderState, effective_restriction

AUDIT_ACTIVATED = "network_authorization_activated"
AUDIT_REVOKED = "network_authorization_revoked"
_REVOKE = "REVOKE"


@dataclass(frozen=True)
class ActivationResult:
    """What was persisted. Informational: it never says that a request may be sent."""
    authorization: StoredAuthorization
    created: bool  # False: a matching record already existed (NOT proof of which invocation wrote it)
    is_highest: bool
    revoked: bool | None  # None: not determinable from the facts read (an older epoch)
    restricted_now: bool  # a ban or cooldown is active on the capability's provider row (never changed here)
    deployment_current: bool  # the record is bound to the highest deployment and the expected identity


@dataclass(frozen=True)
class RevocationResult:
    """What was persisted. Informational: it never says that a request may be sent."""
    authorization: StoredAuthorization  # the revoked epoch, as stored
    revocation: StoredRevocation
    created: bool  # False: a matching event already existed (NOT proof of which invocation wrote it)
    epoch_is_highest: bool
    superseded: bool  # a newer epoch exists; it is not touched


def _utc(value: Any) -> Any:
    """Aware values become UTC; anything else is left for the Stored* constructors to refuse (CorruptHistory)."""
    if isinstance(value, datetime) and value.utcoffset() is not None:
        return as_utc(value)
    return value


def _snapshot(row: Any) -> StoredSnapshot:
    raw = row.canonical_policy
    return StoredSnapshot(row.policy_hash, row.capability, bytes(raw) if isinstance(raw, memoryview) else raw,
                          row.max_lifetime_s)


def _deployment(row: Any) -> StoredDeployment:
    return StoredDeployment(row.generation, row.deployment_id, row.provisioned_by, row.reason, _utc(row.created_at))


def _authorization(row: Any) -> StoredAuthorization:
    return StoredAuthorization(row.capability, row.epoch, row.policy_hash, row.deployment_id, _utc(row.not_before),
                               _utc(row.expires_at), row.lifetime_s, row.operator, row.reason, _utc(row.created_at))


def _revocation(row: Any) -> StoredRevocation:
    return StoredRevocation(row.capability, row.epoch, row.operator, row.reason, _utc(row.created_at))


def _restriction(row: Any, now: datetime) -> RestrictionState:
    """The locked provider row as the pure restriction state. Anything unexpected is a schema mismatch (fail closed)."""
    manual, ban, cooldown = row
    ban, cooldown = _utc(ban), _utc(cooldown)
    if (not isinstance(manual, bool) or not (ban is None or isinstance(ban, datetime) and ban.utcoffset() is not None)
            or not (cooldown is None or isinstance(cooldown, datetime) and cooldown.utcoffset() is not None)):
        raise InternalSchemaMismatch()
    state = ProviderState(manual_block=manual, ban_until=ban, cooldown_until=cooldown)
    return RestrictionState(effective_restriction(state, now).value)


def _first(s: Session, statement: Any) -> Any:
    return s.scalars(statement.execution_options(populate_existing=True)).first()


def _validate(ref: object, confirm: object, expected: object, compiled: object) -> None:
    """Everything that can be refused WITHOUT the database, in this order."""
    if (not isinstance(ref, ActivationRef) or not isinstance(expected, DeploymentIdentity)
            or not isinstance(compiled, CapabilityPolicy)):
        raise ContractError("an activation reference, an expected deployment identity and a policy are required")
    require_confirmation(ref, confirm)  # exact, case-sensitive
    if compiled.capability is not ref.capability:
        raise PolicyMismatch()
    if activation_readiness(compiled):
        raise IncompletePolicy()
    if policy_hash(compiled) != ref.policy_hash:
        raise PolicyMismatch()
    if ref.deployment_id != expected.value:
        raise WrongDeployment()  # a command about a deployment other than the one the caller expects


def _validate_revocation(ref: object, confirm: object) -> None:
    if not isinstance(ref, RevocationRef):
        raise ContractError("a revocation reference is required")
    require_confirmation(ref, confirm)  # exact, case-sensitive


def _lock_provider_row(s: Session, capability: Any) -> Any:
    """Take the capability's ONE provider_state row (the only lock of activation and revocation)."""
    locked = s.execute(text("SELECT manual_block, ban_until, cooldown_until FROM provider_state "
                            "WHERE provider = :name FOR UPDATE"), {"name": state_key(capability)}).first()
    if locked is None:
        raise InternalSchemaMismatch()  # seeded by migrations; never created here
    return tuple(locked)


class NetworkAuthorizationRepository:
    """Activate or revoke one authorization epoch. PostgreSQL only; no Session or Connection is ever handed out;
    nothing is retried. Status and reconciliation are later slices."""

    def __init__(self, engine: Engine) -> None:
        if not isinstance(engine, Engine) or engine.dialect.name != "postgresql":
            raise UnsupportedBackend()
        self._engine = engine

    def activate_authorization(self, ref: ActivationRef, confirm: str, expected: DeploymentIdentity,
                               compiled_policy: CapabilityPolicy) -> ActivationResult:
        """Insert the authorization epoch named by `ref`, or identify the matching record already stored."""
        _validate(ref, confirm, expected, compiled_policy)  # nothing touches the database before this
        capability = ref.capability.value
        try:
            with short_txn(self._engine) as s:
                locked = _lock_provider_row(s, ref.capability)
                now = db_now(s)  # the database clock, after the lock
                restriction = _restriction(locked, now)
                same_key = _first(s, select(NetworkAuthorizationRow).where(
                    NetworkAuthorizationRow.capability == capability,
                    NetworkAuthorizationRow.epoch == ref.expected_epoch))
                top = _first(s, select(NetworkAuthorizationRow).where(NetworkAuthorizationRow.capability == capability)
                             .order_by(NetworkAuthorizationRow.epoch.desc()).limit(1))
                highest = None if top is None else _authorization(top)
                revoked_row = None if highest is None else _first(s, select(NetworkAuthorizationEventRow).where(
                    NetworkAuthorizationEventRow.capability == capability,
                    NetworkAuthorizationEventRow.epoch == highest.epoch,
                    NetworkAuthorizationEventRow.action == _REVOKE))
                deployments = tuple(_deployment(r) for r in s.scalars(
                    select(NetworkDeploymentRow).order_by(NetworkDeploymentRow.generation)
                    .execution_options(populate_existing=True)))
                snap_row = _first(s, select(NetworkPolicySnapshotRow).where(
                    NetworkPolicySnapshotRow.policy_hash == ref.policy_hash))
                existing = None if same_key is None else _authorization(same_key)
                plan = plan_activation(
                    ref, expected, compiled_policy, None if snap_row is None else _snapshot(snap_row), deployments,
                    existing, highest, None if revoked_row is None else _revocation(revoked_row), restriction, now)
                if plan.kind is PlanKind.EXISTING:
                    if existing is None:
                        raise CorruptHistory()
                    return ActivationResult(existing, False, plan.is_highest, plan.revoked, plan.restricted_now,
                                            plan.deployment_current)
                s.execute(insert(NetworkAuthorizationRow).values(
                    capability=capability, epoch=plan.epoch, policy_hash=plan.policy_hash,
                    deployment_id=plan.deployment_id, not_before=plan.not_before, expires_at=plan.expires_at,
                    lifetime_s=plan.lifetime_s, operator=plan.operator, reason=plan.reason, created_at=now))
                s.add(AuditLog(at=now, actor=ref.operator, action=AUDIT_ACTIVATED,
                               detail={"capability": capability, "epoch": plan.epoch, "policy_hash": plan.policy_hash,
                                       "deployment_id": plan.deployment_id, "lifetime_s": plan.lifetime_s,
                                       "reason": plan.reason}))
                created = StoredAuthorization(capability, plan.epoch, plan.policy_hash, plan.deployment_id,
                                              plan.not_before, plan.expires_at, plan.lifetime_s, plan.operator,
                                              plan.reason, now)
                return ActivationResult(created, True, True, False, plan.restricted_now, True)
        except UnknownCommitOutcome as exc:
            raise exc.with_ref(ref) from exc.__cause__

    def revoke_authorization(self, ref: RevocationRef, confirm: str) -> RevocationResult:
        """Insert the REVOKE event of one epoch, or identify the matching event already stored."""
        _validate_revocation(ref, confirm)  # nothing touches the database before this
        capability = ref.capability.value
        try:
            with short_txn(self._engine) as s:
                _lock_provider_row(s, ref.capability)  # the restriction is deliberately never read: it cannot stop this
                now = db_now(s)  # the database clock, after the lock
                row = _first(s, select(NetworkAuthorizationRow).where(
                    NetworkAuthorizationRow.capability == capability, NetworkAuthorizationRow.epoch == ref.epoch))
                top = _first(s, select(NetworkAuthorizationRow).where(NetworkAuthorizationRow.capability == capability)
                             .order_by(NetworkAuthorizationRow.epoch.desc()).limit(1))
                event_row = _first(s, select(NetworkAuthorizationEventRow).where(
                    NetworkAuthorizationEventRow.capability == capability,
                    NetworkAuthorizationEventRow.epoch == ref.epoch, NetworkAuthorizationEventRow.action == _REVOKE))
                authorization = None if row is None else _authorization(row)
                existing = None if event_row is None else _revocation(event_row)
                plan = plan_revocation(ref, authorization, existing, 0 if top is None else top.epoch)
                if authorization is None:
                    raise CorruptHistory()  # the planner refuses a missing authorization; unreachable
                if plan.kind is PlanKind.EXISTING:
                    if existing is None:
                        raise CorruptHistory()
                    return RevocationResult(authorization, existing, False, plan.epoch_is_highest, plan.superseded)
                s.execute(insert(NetworkAuthorizationEventRow).values(
                    capability=capability, epoch=plan.epoch, action=_REVOKE, operator=plan.operator,
                    reason=plan.reason, created_at=now))
                s.add(AuditLog(at=now, actor=ref.operator, action=AUDIT_REVOKED,
                               detail={"capability": capability, "epoch": plan.epoch, "reason": plan.reason}))
                created = StoredRevocation(capability, plan.epoch, plan.operator, plan.reason, now)
                return RevocationResult(authorization, created, True, plan.epoch_is_highest, plan.superseded)
        except UnknownCommitOutcome as exc:
            raise exc.with_ref(ref) from exc.__cause__
