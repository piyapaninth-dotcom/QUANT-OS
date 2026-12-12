"""Pure foundation for the future PostgreSQL authorization repository (M2-C8e-2). No I/O, no database, no clock, no
environment, no transport: every function takes its facts as arguments and either returns a value or raises a typed,
fixed-message error. Nothing here grants network permission; `verify_permission_critical` only says that the supplied
facts are mutually consistent, and a real gate (a later slice) must still commit a marker before any request.

What a match means: reconciliation shows that PERSISTED STATE matches an intended operation. It does not prove that the
invocation whose commit acknowledgement was lost is the one that wrote it (two identical intents are the same intent).
"""
import hashlib
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from types import MappingProxyType
from typing import Any, Self

from tradeplat.market_data.network_capabilities import (
    MAX_INT,
    SCHEMA_VERSION,
    AuthorizationEpoch,
    Capability,
    CapabilityPolicy,
    ContractError,
    DeploymentIdentity,
    activation_readiness,
    parse_capability,
    policy_from_canonical,
    policy_hash,
)

OPERATOR_MAX = 64  # = the column lengths of migration 0007
REASON_MAX = 500
MAX_CANONICAL = 4_096
_HASH = re.compile(r"[0-9a-f]{64}")

# The provider_state row each capability is limited by. Pure metadata: not a gate, no alias, no wildcard.
CAPABILITY_STATE_KEY: MappingProxyType[Capability, str] = MappingProxyType({
    Capability.BINANCE_REST_PUBLIC: "binance_spot",
    Capability.COINGECKO_REST_METADATA: "coingecko_rest_metadata",
    Capability.BINANCE_WS_NOTIFY: "binance_ws_notify",
})


def state_key(capability: object) -> str:
    """The provider_state row name of a capability (a Capability or its exact text); anything else is refused."""
    cap = capability if isinstance(capability, Capability) else parse_capability(capability)
    return CAPABILITY_STATE_KEY[cap]


# --- typed errors: fixed messages (no URL, SQL, credential or caller payload), none retried automatically ---

class AuthorizationOperationError(Exception):
    message = "authorization operation refused"
    requires_operator = True  # True: a person must act; False: the caller may try again after reading the state again

    ref: object | None = None  # the operation reference of an unknown commit, for later read-only reconciliation

    def __init__(self) -> None:
        super().__init__(self.message)

    def with_ref(self, ref: object) -> Self:
        self.ref = ref
        return self


def _error(name: str, text: str, operator: bool = True) -> type[AuthorizationOperationError]:
    return type(name, (AuthorizationOperationError,), {"message": text, "requires_operator": operator})


UnsupportedBackend = _error("UnsupportedBackend", "the database backend is not supported (PostgreSQL only)")
MissingDeployment = _error("MissingDeployment", "no deployment identity is provisioned")
WrongDeployment = _error("WrongDeployment", "the deployment identity is not the expected one")
MissingPolicy = _error("MissingPolicy", "the policy snapshot is not stored")
PolicyMismatch = _error("PolicyMismatch", "the policy differs from the stored or compiled policy")
IncompletePolicy = _error("IncompletePolicy", "the policy is not complete enough for this operation")
MissingAuthorization = _error("MissingAuthorization", "there is no valid authorization for this capability")
ExpiredAuthorization = _error("ExpiredAuthorization", "the authorization has expired")
RevokedAuthorization = _error("RevokedAuthorization", "the authorization was revoked")
ActiveRestriction = _error("ActiveRestriction", "a provider restriction is active", operator=False)
CorruptHistory = _error("CorruptHistory", "the stored authorization history is corrupt or contradictory")
LockTimeout = _error("LockTimeout", "a database lock could not be taken in time; nothing was changed", operator=False)
UnknownCommitOutcome = _error("UnknownCommitOutcome", "the commit outcome is unknown: reconcile before anything else")
OperationConflict = _error("OperationConflict", "the operation key already exists with different content")
ReconciliationIndeterminate = _error("ReconciliationIndeterminate", "the operation outcome cannot be established")
StatementTimeout = _error("StatementTimeout", "a database statement took too long; nothing was changed",
                          operator=False)
DatabaseUnavailable = _error("DatabaseUnavailable",
                             "the database is unavailable or the operation could not complete; nothing was changed",
                             operator=False)
InternalSchemaMismatch = _error("InternalSchemaMismatch",
                                "the stored schema does not match what this code expects")


# --- field validation (exact types: no bool-as-int, no float, no coercion) ---

def _int(name: str, value: object, low: int, high: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise ContractError(f"{name} is out of range or not an integer")
    return value


def _text(name: str, value: object, limit: int) -> str:
    if (not isinstance(value, str) or not value.strip() or len(value) > limit
            or any(ord(c) < 32 or ord(c) == 127 for c in value)):
        raise ContractError(f"{name} must be non-blank printable text of at most {limit} characters")
    return value


def _hash(name: str, value: object) -> str:
    if not isinstance(value, str) or not _HASH.fullmatch(value):
        raise ContractError(f"{name} must be 64 lowercase hex characters")
    return value


def _uuid(name: str, value: object) -> str:
    try:
        return DeploymentIdentity(value).value  # type: ignore[arg-type]
    except ContractError:
        raise ContractError(f"{name} must be a lowercase non-nil UUID text") from None


def _utc(name: str, value: object) -> datetime:
    if not isinstance(value, datetime) or value.utcoffset() != timedelta(0):
        raise ContractError(f"{name} must be an aware UTC datetime")
    return value


def _epoch(name: str, value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ContractError(f"{name} must be an integer")
    return AuthorizationEpoch(value).value


def _lifetime(value: object) -> int:
    return _int("lifetime_s", value, 1, MAX_INT)


def validate_operator(value: object) -> str:
    return _text("operator", value, OPERATOR_MAX)


def validate_reason(value: object) -> str:
    return _text("reason", value, REASON_MAX)


def validate_policy_hash(value: object) -> str:
    return _hash("policy_hash", value)


def _corrupt(check: Any, *args: Any) -> None:
    """Stored facts that break the contract are CORRUPT history, never repaired and never partly used."""
    try:
        check(*args)
    except (ContractError, TypeError, ValueError, AttributeError, OverflowError):
        raise CorruptHistory() from None


# --- operation references (immutable; the caller supplies every key, nothing is generated here) ---

class OperationKind(StrEnum):
    POLICY_REGISTER = "POLICY_REGISTER"
    DEPLOYMENT_PROVISION = "DEPLOYMENT_PROVISION"
    DEPLOYMENT_ROTATE = "DEPLOYMENT_ROTATE"
    AUTHORIZATION_ACTIVATE = "AUTHORIZATION_ACTIVATE"
    AUTHORIZATION_REVOKE = "AUTHORIZATION_REVOKE"


@dataclass(frozen=True)
class PolicyRegisterRef:
    canonical: bytes
    policy_hash: str
    kind = OperationKind.POLICY_REGISTER

    def __post_init__(self) -> None:
        policy = policy_from_canonical(self.canonical)  # ContractError when not canonical
        if policy_hash(policy) != _hash("policy_hash", self.policy_hash):
            raise ContractError("policy_hash is not the hash of the canonical bytes")
        if policy.max_lifetime_s is None:
            raise IncompletePolicy()  # the stored snapshot needs a lifetime ceiling (a NOT NULL column)

    @classmethod
    def of(cls, canonical: bytes) -> PolicyRegisterRef:
        return cls(canonical, policy_hash(policy_from_canonical(canonical)))


@dataclass(frozen=True)
class DeploymentRef:
    kind: OperationKind  # DEPLOYMENT_PROVISION or DEPLOYMENT_ROTATE
    deployment_id: str
    operator: str
    reason: str
    intended_generation: int | None = None  # only when the caller knows it; the repository allocates the real one

    def __post_init__(self) -> None:
        if self.kind not in (OperationKind.DEPLOYMENT_PROVISION, OperationKind.DEPLOYMENT_ROTATE):
            raise ContractError("a deployment reference is a provision or a rotation")
        _uuid("deployment_id", self.deployment_id)
        _text("operator", self.operator, OPERATOR_MAX)
        _text("reason", self.reason, REASON_MAX)
        if self.intended_generation is not None:
            _int("intended_generation", self.intended_generation, 1, MAX_INT)
            # migration 0007 does not record the operation kind, so the kind is tied to the generation instead
            if (self.intended_generation == 1) != (self.kind is OperationKind.DEPLOYMENT_PROVISION):
                raise ContractError("a provision is generation 1 and a rotation is a later generation")


def kind_fits_generation(kind: OperationKind, generation: int) -> bool:
    """PROVISION is generation 1 only; ROTATE is any later generation."""
    return (generation == 1) == (kind is OperationKind.DEPLOYMENT_PROVISION)


@dataclass(frozen=True)
class ActivationRef:
    capability: Capability
    expected_epoch: int  # compare-and-set: the epoch the caller expects to create (highest seen + 1)
    policy_hash: str
    deployment_id: str
    lifetime_s: int
    operator: str
    reason: str
    kind = OperationKind.AUTHORIZATION_ACTIVATE

    def __post_init__(self) -> None:
        if not isinstance(self.capability, Capability):
            raise ContractError("capability must be a Capability")
        _epoch("expected_epoch", self.expected_epoch)
        _hash("policy_hash", self.policy_hash)
        _uuid("deployment_id", self.deployment_id)
        _lifetime(self.lifetime_s)
        _text("operator", self.operator, OPERATOR_MAX)
        _text("reason", self.reason, REASON_MAX)


@dataclass(frozen=True)
class RevocationRef:
    capability: Capability
    epoch: int
    operator: str
    reason: str
    kind = OperationKind.AUTHORIZATION_REVOKE

    def __post_init__(self) -> None:
        if not isinstance(self.capability, Capability):
            raise ContractError("capability must be a Capability")
        _epoch("epoch", self.epoch)
        _text("operator", self.operator, OPERATOR_MAX)
        _text("reason", self.reason, REASON_MAX)


OperationRef = PolicyRegisterRef | DeploymentRef | ActivationRef | RevocationRef


def natural_key(ref: OperationRef) -> tuple[str, ...]:
    """The stable identity the database already enforces. It names a record, it does not prove an invocation."""
    if isinstance(ref, PolicyRegisterRef):
        return ("policy", ref.policy_hash)
    if isinstance(ref, DeploymentRef):
        return ("deployment", ref.deployment_id)
    if isinstance(ref, ActivationRef):
        return ("authorization", ref.capability.value, str(ref.expected_epoch))
    if isinstance(ref, RevocationRef):
        return ("revocation", ref.capability.value, str(ref.epoch))
    raise ContractError("unknown operation reference")


# --- confirmation phrases: deliberate confirmation of one exact operation, not authentication ---

def confirmation_phrase(ref: DeploymentRef | ActivationRef | RevocationRef) -> str:
    if isinstance(ref, DeploymentRef):
        verb = "PROVISION" if ref.kind is OperationKind.DEPLOYMENT_PROVISION else "ROTATE"
        gen = "" if ref.intended_generation is None else f" GENERATION {ref.intended_generation}"
        return f"{verb} DEPLOYMENT {ref.deployment_id}{gen}"
    if isinstance(ref, ActivationRef):
        return (f"ACTIVATE {ref.capability.value} EPOCH {ref.expected_epoch} POLICY {ref.policy_hash} "
                f"DEPLOYMENT {ref.deployment_id} LIFETIME {ref.lifetime_s}")
    if isinstance(ref, RevocationRef):
        return f"REVOKE {ref.capability.value} EPOCH {ref.epoch}"
    raise ContractError("this operation has no confirmation phrase")


def require_confirmation(ref: DeploymentRef | ActivationRef | RevocationRef, text: object) -> None:
    """Exact, case-sensitive equality; raises ContractError otherwise. Nothing about the operator is inferred."""
    if not isinstance(text, str) or text != confirmation_phrase(ref):
        raise ContractError("the confirmation does not match this operation")


# --- stored facts (caller-supplied views of rows; invalid construction is CorruptHistory) ---

@dataclass(frozen=True)
class StoredSnapshot:
    policy_hash: str
    capability: str
    canonical_policy: bytes
    max_lifetime_s: int

    def __post_init__(self) -> None:
        def check() -> None:
            _hash("policy_hash", self.policy_hash)
            parse_capability(self.capability)
            if not isinstance(self.canonical_policy, bytes) or not 1 <= len(self.canonical_policy) <= MAX_CANONICAL:
                raise ContractError("canonical_policy size")
            _lifetime(self.max_lifetime_s)
        _corrupt(check)


@dataclass(frozen=True)
class StoredDeployment:
    generation: int
    deployment_id: str
    operator: str
    reason: str
    created_at: datetime

    def __post_init__(self) -> None:
        def check() -> None:
            _int("generation", self.generation, 1, MAX_INT)
            _uuid("deployment_id", self.deployment_id)
            _text("operator", self.operator, OPERATOR_MAX)
            _text("reason", self.reason, REASON_MAX)
            _utc("created_at", self.created_at)
        _corrupt(check)


@dataclass(frozen=True)
class StoredAuthorization:
    capability: str
    epoch: int
    policy_hash: str
    deployment_id: str
    not_before: datetime
    expires_at: datetime
    lifetime_s: int
    operator: str
    reason: str
    created_at: datetime

    def __post_init__(self) -> None:
        def check() -> None:
            parse_capability(self.capability)
            _epoch("epoch", self.epoch)
            _hash("policy_hash", self.policy_hash)
            _uuid("deployment_id", self.deployment_id)
            _utc("not_before", self.not_before)
            _utc("expires_at", self.expires_at)
            _utc("created_at", self.created_at)
            _lifetime(self.lifetime_s)
            if self.expires_at - self.not_before != timedelta(seconds=self.lifetime_s):
                raise ContractError("expires_at is not not_before plus the lifetime")
            _text("operator", self.operator, OPERATOR_MAX)
            _text("reason", self.reason, REASON_MAX)
        _corrupt(check)


@dataclass(frozen=True)
class StoredRevocation:
    capability: str
    epoch: int
    operator: str
    reason: str
    created_at: datetime

    def __post_init__(self) -> None:
        def check() -> None:
            parse_capability(self.capability)
            _epoch("epoch", self.epoch)
            _text("operator", self.operator, OPERATOR_MAX)
            _text("reason", self.reason, REASON_MAX)
            _utc("created_at", self.created_at)
        _corrupt(check)


# --- policy snapshot verification ---

def snapshot_of(ref: PolicyRegisterRef) -> StoredSnapshot:
    """The snapshot row a registration stores. Capability and lifetime come ONLY from the decoded policy bytes."""
    if not isinstance(ref, PolicyRegisterRef):
        raise ContractError("a policy registration reference is required")
    policy = policy_from_canonical(ref.canonical)
    if policy.max_lifetime_s is None:
        raise IncompletePolicy()
    return StoredSnapshot(ref.policy_hash, policy.capability.value, ref.canonical, policy.max_lifetime_s)


def verify_snapshot(snap: StoredSnapshot, *, compiled_hash: str | None = None,
                    require_ready: bool = False) -> CapabilityPolicy:
    """Stored bytes -> the decoded policy, or a typed refusal. Never repairs and never queries anything."""
    if not isinstance(snap, StoredSnapshot):
        raise CorruptHistory()
    if hashlib.sha256(snap.canonical_policy).hexdigest() != snap.policy_hash:
        raise CorruptHistory()
    try:
        policy = policy_from_canonical(snap.canonical_policy)
    except ContractError:
        raise CorruptHistory() from None
    if (policy.schema_version != SCHEMA_VERSION or policy.capability.value != snap.capability
            or policy.max_lifetime_s != snap.max_lifetime_s or policy_hash(policy) != snap.policy_hash):
        raise CorruptHistory()
    if compiled_hash is not None and _hash("compiled_hash", compiled_hash) != snap.policy_hash:
        raise PolicyMismatch()
    if require_ready and activation_readiness(policy):
        raise IncompletePolicy()
    return policy


# --- deployment generations ---

def check_deployments(rows: object) -> tuple[StoredDeployment, ...]:
    """Strictly increasing generations and unique deployment ids, oldest first. Gaps are allowed."""
    if not isinstance(rows, tuple) or not all(isinstance(r, StoredDeployment) for r in rows):
        raise CorruptHistory()
    if any(a.generation >= b.generation for a, b in zip(rows, rows[1:], strict=False)):
        raise CorruptHistory()
    if len({r.deployment_id for r in rows}) != len(rows):
        raise CorruptHistory()
    return rows


def require_expected_deployment(rows: object, expected: object) -> StoredDeployment:
    """The HIGHEST generation must be the out-of-band expected identity. A match does NOT detect a database restore."""
    checked = check_deployments(rows)
    if not checked:
        raise MissingDeployment()
    if not isinstance(expected, DeploymentIdentity) or checked[-1].deployment_id != expected.value:
        raise WrongDeployment()
    return checked[-1]


# --- reconciliation ---

class Reconciled(StrEnum):
    FOUND = "FOUND"
    NOT_FOUND = "NOT_FOUND"
    INDETERMINATE = "INDETERMINATE"


class ReadCondition(StrEnum):
    OK = "OK"  # a complete, successful authoritative read
    DATABASE_UNAVAILABLE = "DATABASE_UNAVAILABLE"
    INCOMPLETE_READ = "INCOMPLETE_READ"
    UNRESOLVED_VISIBILITY = "UNRESOLVED_VISIBILITY"  # a concurrent transaction may still commit


class Detail(StrEnum):
    MATCH = "MATCH"  # persisted state matches the intended operation (NOT proof of which invocation wrote it)
    KEY_ABSENT = "KEY_ABSENT"  # the authoritative read did not observe the key; a later commit is still possible
    KEY_CONFLICT = "KEY_CONFLICT"  # the key exists with different content: distinct from a missing key
    CORRUPT = "CORRUPT"
    UNAVAILABLE = "UNAVAILABLE"
    INCOMPLETE = "INCOMPLETE"
    UNRESOLVED_VISIBILITY = "UNRESOLVED_VISIBILITY"


_DETAIL_OF = {ReadCondition.DATABASE_UNAVAILABLE: Detail.UNAVAILABLE, ReadCondition.INCOMPLETE_READ: Detail.INCOMPLETE,
              ReadCondition.UNRESOLVED_VISIBILITY: Detail.UNRESOLVED_VISIBILITY}


@dataclass(frozen=True)
class ReconciliationResult:
    state: Reconciled
    detail: Detail  # no retry is ever implied by any state


def _matches(ref: OperationRef, row: object) -> bool | None:
    """True/False for a row of the right type for `ref` (False = same key, different content); None = wrong type."""
    if isinstance(ref, PolicyRegisterRef) and isinstance(row, StoredSnapshot):
        return row.policy_hash == ref.policy_hash and row.canonical_policy == ref.canonical
    if isinstance(ref, DeploymentRef) and isinstance(row, StoredDeployment):
        return (row.deployment_id == ref.deployment_id and row.operator == ref.operator and row.reason == ref.reason
                and ref.intended_generation in (None, row.generation)
                and kind_fits_generation(ref.kind, row.generation))
    if isinstance(ref, ActivationRef) and isinstance(row, StoredAuthorization):
        return (row.capability == ref.capability.value and row.epoch == ref.expected_epoch
                and row.policy_hash == ref.policy_hash and row.deployment_id == ref.deployment_id
                and row.lifetime_s == ref.lifetime_s and row.operator == ref.operator and row.reason == ref.reason)
    if isinstance(ref, RevocationRef) and isinstance(row, StoredRevocation):
        return (row.capability == ref.capability.value and row.epoch == ref.epoch
                and row.operator == ref.operator and row.reason == ref.reason)
    return None


def _key_of(row: object) -> tuple[str, ...] | None:
    if isinstance(row, StoredSnapshot):
        return ("policy", row.policy_hash)
    if isinstance(row, StoredDeployment):
        return ("deployment", row.deployment_id)
    if isinstance(row, StoredAuthorization):
        return ("authorization", row.capability, str(row.epoch))
    if isinstance(row, StoredRevocation):
        return ("revocation", row.capability, str(row.epoch))
    return None


def reconcile(ref: OperationRef, rows: object, condition: ReadCondition = ReadCondition.OK) -> ReconciliationResult:
    """Classify what an authoritative read of ONE natural key returned. `rows` holds the rows found for that key."""
    if condition is not ReadCondition.OK:
        detail = _DETAIL_OF.get(condition) if isinstance(condition, ReadCondition) else Detail.CORRUPT
        return ReconciliationResult(Reconciled.INDETERMINATE, detail or Detail.CORRUPT)
    if not isinstance(rows, tuple) or len(rows) > 1:
        return ReconciliationResult(Reconciled.INDETERMINATE, Detail.CORRUPT)
    if not rows:
        return ReconciliationResult(Reconciled.NOT_FOUND, Detail.KEY_ABSENT)
    row = rows[0]
    if _key_of(row) != natural_key(ref):
        return ReconciliationResult(Reconciled.INDETERMINATE, Detail.CORRUPT)  # a row for another key was supplied
    same = _matches(ref, row)
    if same is None:
        return ReconciliationResult(Reconciled.INDETERMINATE, Detail.CORRUPT)
    if same:
        return ReconciliationResult(Reconciled.FOUND, Detail.MATCH)
    return ReconciliationResult(Reconciled.INDETERMINATE, Detail.KEY_CONFLICT)


# --- two verification levels ---

@dataclass(frozen=True)
class VerifiedFacts:
    """The supplied facts are consistent. This is NOT permission: a real gate still has to commit a marker first."""
    capability: Capability
    epoch: int
    expires_at: datetime


@dataclass(frozen=True)
class CriticalFacts:
    """Everything needed to judge ONE attempt (the highest rows only). Built by a repository inside its transaction."""
    capability: Capability
    now: datetime  # from the database clock, read after the locks
    snapshot: StoredSnapshot | None
    deployments: tuple[StoredDeployment, ...]
    authorization: StoredAuthorization | None
    revocation: StoredRevocation | None  # the revocation of exactly that epoch, if any
    restricted: bool  # the capability's own provider_state row


def verify_permission_critical(facts: CriticalFacts, *, expected: DeploymentIdentity,
                               compiled_hash: str) -> VerifiedFacts:
    """Permission-critical level: only the facts needed now. It does NOT prove that the whole history is intact."""
    if not isinstance(facts, CriticalFacts) or not isinstance(facts.capability, Capability) or not isinstance(
            facts.restricted, bool):
        raise CorruptHistory()
    _corrupt(_utc, "now", facts.now)
    if facts.snapshot is None:
        raise MissingPolicy()
    policy = verify_snapshot(facts.snapshot, compiled_hash=compiled_hash, require_ready=True)
    if policy.capability is not facts.capability:
        raise CorruptHistory()
    deployment = require_expected_deployment(facts.deployments, expected)
    auth = facts.authorization
    if auth is None:
        raise MissingAuthorization()
    if not isinstance(auth, StoredAuthorization) or auth.capability != facts.capability.value:
        raise CorruptHistory()
    if auth.policy_hash != facts.snapshot.policy_hash or auth.lifetime_s > facts.snapshot.max_lifetime_s:
        raise CorruptHistory()
    if auth.deployment_id != deployment.deployment_id:
        raise WrongDeployment()
    if facts.revocation is not None and (
            not isinstance(facts.revocation, StoredRevocation) or facts.revocation.capability != auth.capability
            or facts.revocation.epoch != auth.epoch):
        raise CorruptHistory()
    if facts.revocation is not None:
        raise RevokedAuthorization()
    if facts.now >= auth.expires_at:
        raise ExpiredAuthorization()
    if facts.now < auth.not_before:
        raise MissingAuthorization()  # not valid yet counts as no authorization
    if facts.restricted:
        raise ActiveRestriction()
    return VerifiedFacts(facts.capability, auth.epoch, auth.expires_at)


@dataclass(frozen=True)
class AuditReport:
    deployments: int
    snapshots: int
    authorizations: int
    revocations: int


def audit_history(deployments: object, snapshots: object, authorizations: object,
                  revocations: object) -> AuditReport:
    """Full-history level on a caller-bounded copy: any contradiction raises CorruptHistory (nothing is repaired).
    No row ceiling is invented here; the caller decides how much history to pass."""
    deps = check_deployments(deployments)
    if not (isinstance(snapshots, tuple) and isinstance(authorizations, tuple) and isinstance(revocations, tuple)):
        raise CorruptHistory()
    if not (all(isinstance(s, StoredSnapshot) for s in snapshots)
            and all(isinstance(a, StoredAuthorization) for a in authorizations)
            and all(isinstance(r, StoredRevocation) for r in revocations)):
        raise CorruptHistory()
    by_hash = {s.policy_hash: s for s in snapshots}
    if len(by_hash) != len(snapshots):
        raise CorruptHistory()
    for snap in snapshots:
        verify_snapshot(snap)
    known_deployments = {d.deployment_id for d in deps}
    last: dict[str, int] = {}
    for a in authorizations:  # oldest first per capability
        snap = by_hash.get(a.policy_hash)
        if (snap is None or snap.capability != a.capability or a.deployment_id not in known_deployments
                or a.lifetime_s > snap.max_lifetime_s or a.epoch <= last.get(a.capability, 0)):
            raise CorruptHistory()
        last[a.capability] = a.epoch
    existing = {(a.capability, a.epoch) for a in authorizations}
    seen: set[tuple[str, int]] = set()
    for r in revocations:
        key = (r.capability, r.epoch)
        if key not in existing or key in seen:
            raise CorruptHistory()
        seen.add(key)
    return AuditReport(len(deps), len(snapshots), len(authorizations), len(revocations))


# --- activation and revocation decisions (pure: the repository applies a plan inside its own transaction) ---
# A plan or verdict is NOT permission. It never contains a token, a flag that allows a request, or a transport.

class RestrictionState(StrEnum):
    """The capability's own provider restriction at the database instant, as the repository derived it."""
    CLEAR = "CLEAR"
    COOLDOWN = "COOLDOWN"
    BAN = "BAN"
    MANUAL_BLOCK = "MANUAL_BLOCK"


class PlanKind(StrEnum):
    EXISTING = "EXISTING"  # a matching record is already stored: nothing is written
    INSERT = "INSERT"


@dataclass(frozen=True)
class ActivationPlan:
    kind: PlanKind
    created: bool  # True only for INSERT
    capability: Capability
    epoch: int
    policy_hash: str
    deployment_id: str
    lifetime_s: int
    not_before: datetime
    expires_at: datetime
    operator: str
    reason: str
    restricted_now: bool  # a ban or cooldown is active (informational; never cleared here)
    is_highest: bool
    revoked: bool | None  # None: the supplied facts do not say (an older epoch whose revocation was not supplied)
    deployment_current: bool  # the record is bound to the highest deployment AND the expected identity


def _head(ref: ActivationRef, auth: object, rev: object) -> None:
    """The highest authorization and its revocation must be well formed and belong together."""
    if auth is not None and (not isinstance(auth, StoredAuthorization) or auth.capability != ref.capability.value):
        raise CorruptHistory()
    if rev is not None and (auth is None or not isinstance(rev, StoredRevocation)
                            or (rev.capability, rev.epoch) != (auth.capability, auth.epoch)):
        raise CorruptHistory()


def _same_key(ref: ActivationRef, row: object, highest: object) -> StoredAuthorization | None:
    if row is None:
        return None
    if (not isinstance(row, StoredAuthorization) or row.capability != ref.capability.value
            or row.epoch != ref.expected_epoch or not isinstance(highest, StoredAuthorization)
            or highest.epoch < row.epoch or (highest.epoch == row.epoch and highest != row)):
        raise CorruptHistory()
    return row


def plan_activation(ref: ActivationRef, expected_deployment: DeploymentIdentity, compiled_policy: CapabilityPolicy,
                    snapshot: StoredSnapshot | None, deployments: tuple[StoredDeployment, ...],
                    existing_same_key: StoredAuthorization | None,
                    highest_authorization: StoredAuthorization | None, highest_revocation: StoredRevocation | None,
                    restriction: RestrictionState, now: datetime) -> ActivationPlan:
    """Decide one activation from supplied facts. Caller mistakes raise ContractError; every other refusal is a typed
    fixed-message error. `now` is the trusted database instant: this module never reads a clock."""
    if (not isinstance(ref, ActivationRef) or not isinstance(expected_deployment, DeploymentIdentity)
            or not isinstance(compiled_policy, CapabilityPolicy) or not isinstance(restriction, RestrictionState)):
        raise ContractError("activation inputs have the wrong types")
    _utc("now", now)
    _head(ref, highest_authorization, highest_revocation)
    deps = check_deployments(deployments)
    existing = _same_key(ref, existing_same_key, highest_authorization)
    restricted_now = restriction in (RestrictionState.COOLDOWN, RestrictionState.BAN)
    if existing is not None:  # key first: a stored record stays identifiable after rotation, but is never revived
        if not deps:
            raise CorruptHistory()  # the row's foreign key means a deployment must exist
        if not _matches(ref, existing):
            raise OperationConflict()
        if not isinstance(highest_authorization, StoredAuthorization):
            raise CorruptHistory()  # unreachable after _same_key; keeps the type honest
        is_highest = highest_authorization.epoch == existing.epoch
        return ActivationPlan(
            PlanKind.EXISTING, False, ref.capability, existing.epoch, existing.policy_hash, existing.deployment_id,
            existing.lifetime_s, existing.not_before, existing.expires_at, existing.operator, existing.reason,
            restricted_now, is_highest, (highest_revocation is not None) if is_highest else None,
            deps[-1].deployment_id == existing.deployment_id == expected_deployment.value)
    if ref.deployment_id != expected_deployment.value:
        raise WrongDeployment()
    if compiled_policy.capability is not ref.capability:
        raise PolicyMismatch()
    if activation_readiness(compiled_policy):
        raise IncompletePolicy()
    if policy_hash(compiled_policy) != ref.policy_hash:
        raise PolicyMismatch()
    require_expected_deployment(deps, expected_deployment)
    if snapshot is None:
        raise MissingPolicy()
    stored = verify_snapshot(snapshot, compiled_hash=ref.policy_hash, require_ready=True)
    if stored.capability is not ref.capability:
        raise CorruptHistory()
    if ref.lifetime_s > snapshot.max_lifetime_s:
        raise OperationConflict()  # the caller asked for more than the stored policy allows
    highest = highest_authorization.epoch if highest_authorization is not None else 0
    try:
        wanted = AuthorizationEpoch(highest + 1).value
    except ContractError:
        raise OperationConflict() from None  # the epoch counter is exhausted
    if ref.expected_epoch != wanted:
        raise OperationConflict()  # stale or gapped: the caller must read the state again
    if restriction is RestrictionState.MANUAL_BLOCK:
        raise ActiveRestriction()
    try:
        expires_at = now + timedelta(seconds=ref.lifetime_s)  # exact: microseconds are kept
    except OverflowError:
        raise OperationConflict() from None
    return ActivationPlan(PlanKind.INSERT, True, ref.capability, ref.expected_epoch, ref.policy_hash,
                          ref.deployment_id, ref.lifetime_s, now, expires_at, ref.operator, ref.reason,
                          restricted_now, True, False, True)


@dataclass(frozen=True)
class RevocationPlan:
    kind: PlanKind
    created: bool
    capability: Capability
    epoch: int
    operator: str
    reason: str
    epoch_is_highest: bool
    superseded: bool  # a newer epoch exists; revoking this one does not touch it


def plan_revocation(ref: RevocationRef, authorization: StoredAuthorization | None,
                    existing_event: StoredRevocation | None, highest_epoch: int) -> RevocationPlan:
    """Decide one revocation. Expired and superseded epochs may be revoked; nothing falls back to an older epoch."""
    if not isinstance(ref, RevocationRef):
        raise ContractError("a revocation reference is required")
    if authorization is None:
        raise MissingAuthorization()
    if (not isinstance(authorization, StoredAuthorization) or authorization.capability != ref.capability.value
            or authorization.epoch != ref.epoch or isinstance(highest_epoch, bool)
            or not isinstance(highest_epoch, int) or highest_epoch < ref.epoch):
        raise CorruptHistory()
    highest = highest_epoch == ref.epoch
    if existing_event is None:
        return RevocationPlan(PlanKind.INSERT, True, ref.capability, ref.epoch, ref.operator, ref.reason,
                              highest, not highest)
    if (not isinstance(existing_event, StoredRevocation) or existing_event.capability != ref.capability.value
            or existing_event.epoch != ref.epoch):
        raise CorruptHistory()
    if not _matches(ref, existing_event):
        raise OperationConflict()
    return RevocationPlan(PlanKind.EXISTING, False, ref.capability, ref.epoch, existing_event.operator,
                          existing_event.reason, highest, not highest)


class StatusCode(StrEnum):
    EFFECTIVE = "EFFECTIVE"
    MISSING_DEPLOYMENT = "MISSING_DEPLOYMENT"
    WRONG_DEPLOYMENT = "WRONG_DEPLOYMENT"
    MISSING_POLICY = "MISSING_POLICY"
    POLICY_MISMATCH = "POLICY_MISMATCH"
    INCOMPLETE_POLICY = "INCOMPLETE_POLICY"
    MISSING_AUTHORIZATION = "MISSING_AUTHORIZATION"
    NOT_YET_VALID = "NOT_YET_VALID"
    EXPIRED = "EXPIRED"
    REVOKED = "REVOKED"
    ACTIVE_RESTRICTION = "ACTIVE_RESTRICTION"
    TIME_UNAVAILABLE = "TIME_UNAVAILABLE"
    CORRUPT_HISTORY = "CORRUPT_HISTORY"


_STATUS_OF: MappingProxyType[type, StatusCode] = MappingProxyType({
    MissingDeployment: StatusCode.MISSING_DEPLOYMENT, WrongDeployment: StatusCode.WRONG_DEPLOYMENT,
    MissingPolicy: StatusCode.MISSING_POLICY, PolicyMismatch: StatusCode.POLICY_MISMATCH,
    IncompletePolicy: StatusCode.INCOMPLETE_POLICY, MissingAuthorization: StatusCode.MISSING_AUTHORIZATION,
    ExpiredAuthorization: StatusCode.EXPIRED, RevokedAuthorization: StatusCode.REVOKED,
    ActiveRestriction: StatusCode.ACTIVE_RESTRICTION, CorruptHistory: StatusCode.CORRUPT_HISTORY})


@dataclass(frozen=True)
class StatusVerdict:
    """Informational only: a later request must re-verify under its own lock. Never a token."""
    code: StatusCode
    record_exists: bool  # an authorization row is part of the facts
    effective: bool  # that record is usable right now by the permission-critical rules
    restricted: bool | None  # the capability's provider restriction, independent of the code (None: unknown)
    deployment_current: bool | None  # the record is bound to the highest deployment (None: not determinable)


def status_verdict(facts: CriticalFacts, *, expected: DeploymentIdentity, compiled_hash: str) -> StatusVerdict:
    """Wrap verify_permission_critical into a name. Missing time or any unreadable fact is never `effective`."""
    auth = facts.authorization if isinstance(facts, CriticalFacts) else None
    exists = isinstance(auth, StoredAuthorization)
    restricted = facts.restricted if isinstance(facts, CriticalFacts) and isinstance(facts.restricted, bool) else None
    current: bool | None = None
    if isinstance(auth, StoredAuthorization):
        try:
            deps = check_deployments(facts.deployments)
            current = bool(deps) and deps[-1].deployment_id == auth.deployment_id == expected.value
        except (AuthorizationOperationError, AttributeError, TypeError):
            current = None
    if isinstance(facts, CriticalFacts) and facts.now is None:
        return StatusVerdict(StatusCode.TIME_UNAVAILABLE, exists, False, restricted, current)
    try:
        verify_permission_critical(facts, expected=expected, compiled_hash=compiled_hash)
    except AuthorizationOperationError as exc:
        code = _STATUS_OF.get(type(exc), StatusCode.CORRUPT_HISTORY)
        if code is StatusCode.MISSING_AUTHORIZATION and exists:
            code = StatusCode.NOT_YET_VALID  # the verifier reports "not valid yet" as no authorization
        return StatusVerdict(code, exists, False, restricted, current)
    except (ContractError, TypeError, ValueError, AttributeError, OverflowError):
        return StatusVerdict(StatusCode.CORRUPT_HISTORY, exists, False, restricted, current)
    return StatusVerdict(StatusCode.EFFECTIVE, True, True, restricted, current)
