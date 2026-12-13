"""The PostgreSQL capability request gate, check path only (M2-C8e-5c-B). NOT connected to anything.

No transport builds it, no factory exists, and `record` and `finish` are not implemented yet (a later slice), so this
class is not yet a complete `RequestGate` and nothing that can reach the network may use it. A valid check here would
still not enable a single request: the shared transport refuses every non-mock HTTP transport.

`check(path)` is ONE short READ COMMITTED transaction: it locks the capability's single provider_state row, reads the
database clock after the lock, reads the highest deployment, the highest authorization, that epoch's revocation and the
authorization's own policy snapshot, lets the pure permission contract judge the facts, applies the existing restriction
and marker policy, saves ONLY the marker columns and commits. It returns None only after that COMMIT succeeded. Pure
verification alone never permits anything: the committed marker is part of the permission, and the marker is liveness,
never an authorization token (every later check verifies everything again).

One gate object is one SESSION with one holder id. It ends for good on a lost marker, an unknown COMMIT or an unexpected
programming error; a refusal leaves it usable and writes nothing. Nothing here retries.

NOT guaranteed: the check and the HTTP send are not atomic (a revocation after the COMMIT cannot recall a request
that is already allowed), and a restored older database copy rewinds authorizations, revocations, restrictions
and markers.
"""
import math
import uuid
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from tradeplat.db import (
    NetworkAuthorizationEventRow,
    NetworkAuthorizationRow,
    NetworkDeploymentRow,
    NetworkPolicySnapshotRow,
    ProviderStateRow,
    as_utc,
)
from tradeplat.market_data._network_repository_txn import db_now, short_txn
from tradeplat.market_data.network_authorization_contract import (
    AuthorizationOperationError,
    CorruptHistory,
    CriticalFacts,
    DatabaseUnavailable,
    InternalSchemaMismatch,
    LockTimeout,
    OperationConflict,
    StatementTimeout,
    StoredAuthorization,
    StoredDeployment,
    StoredRevocation,
    StoredSnapshot,
    UnknownCommitOutcome,
    state_key,
)
from tradeplat.market_data.network_capabilities import (
    Capability,
    CapabilityPolicy,
    ContractError,
    DeploymentIdentity,
    activation_readiness,
    policy_hash,
)
from tradeplat.market_data.network_permission_contract import (
    MESSAGES,
    AttemptRequest,
    PermissionRefusal,
    PermissionRefusalCode,
    check_capability_attempt,
)
from tradeplat.market_data.provider_state import (
    Effective,
    ProviderState,
    SessionLost,
    authorize_request,
    effective_restriction,
)
from tradeplat.market_data.providers.base import ProviderError, ProviderGateUnavailable

# The same value as the legacy request gate's marker margin and its deadline ceiling; a test pins both to that gate so
# the two can never drift apart. They are inherited limits, NOT an approved operational policy: the owner decides.
MARKER_MARGIN_S = 30
MAX_DEADLINE_S = 3_600
_REVOKE = "REVOKE"


class CapabilityGateRefused(ProviderGateUnavailable):
    """The pure contract refused this attempt. Fixed text; `code` says why; no caller value is ever included."""

    def __init__(self, code: PermissionRefusalCode, *, endpoint: str | None = None) -> None:
        super().__init__(MESSAGES[code], request_sent=False)  # the text stays fixed: the endpoint is only an attribute
        self.endpoint = endpoint if isinstance(endpoint, str) else None
        self.code = code
        self.requires_operator = PermissionRefusal(code).requires_operator


_DATABASE_DEFAULT = "the request gate could not complete"
_DATABASE_TEXT: dict[type, str] = {
    LockTimeout: "the request gate could not take its lock in time",
    StatementTimeout: "the request gate statement took too long",
    DatabaseUnavailable: "the request gate database is unavailable",
    InternalSchemaMismatch: "the request gate found an unexpected stored schema",
    OperationConflict: _DATABASE_DEFAULT,
}


def _unsent(error: ProviderGateUnavailable, path: object) -> ProviderGateUnavailable:
    """The endpoint is carried as an attribute only, so the message text is never built from a caller value."""
    error.endpoint = path if isinstance(path, str) else None
    return error


def _utc(value: Any) -> Any:
    """Aware values become UTC (microseconds kept); anything else is left for the Stored* constructors to refuse."""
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


def _provider_state(row: Any) -> ProviderState:
    """The restriction and marker columns only (strikes and history are neither read nor written by a check)."""
    ban, cooldown, until = _utc(row.ban_until), _utc(row.cooldown_until), _utc(row.in_flight_until)
    holder, epoch = row.in_flight_holder, row.in_flight_epoch
    if (not isinstance(row.manual_block, bool) or isinstance(epoch, bool) or not isinstance(epoch, int) or epoch < 0
            or not (holder is None or isinstance(holder, str))
            or any(not (v is None or isinstance(v, datetime) and v.utcoffset() is not None)
                   for v in (ban, cooldown, until))):
        raise CorruptHistory()
    return ProviderState(manual_block=row.manual_block, ban_until=ban, cooldown_until=cooldown, in_flight_holder=holder,
                         in_flight_epoch=epoch, in_flight_until=until)


def _first(s: Session, statement: Any) -> Any:
    return s.scalars(statement.execution_options(populate_existing=True)).first()


def _lock_provider_row(s: Session, key: str) -> Any:
    """The capability's ONE provider_state row, locked FOR UPDATE. A missing row refuses: it is never created here."""
    row = _first(s, select(ProviderStateRow).where(ProviderStateRow.provider == key).with_for_update())
    if row is None:
        raise InternalSchemaMismatch()
    return row


def _read_facts(s: Session, capability: Capability, now: datetime, restricted: bool,
                compiled_hash: str) -> CriticalFacts:
    """The highest rows only: one deployment, one authorization, its revocation and its own policy snapshot."""
    name = capability.value
    deployment = _first(s, select(NetworkDeploymentRow).order_by(NetworkDeploymentRow.generation.desc()).limit(1))
    top = _first(s, select(NetworkAuthorizationRow).where(NetworkAuthorizationRow.capability == name)
                 .order_by(NetworkAuthorizationRow.epoch.desc()).limit(1))
    authorization = None if top is None else _authorization(top)
    revocation = None
    if authorization is not None:
        revocation = _first(s, select(NetworkAuthorizationEventRow).where(
            NetworkAuthorizationEventRow.capability == name, NetworkAuthorizationEventRow.epoch == authorization.epoch,
            NetworkAuthorizationEventRow.action == _REVOKE))
        revocation = None if revocation is None else _revocation(revocation)
    # the authorization's OWN policy decides which snapshot is read: a newer compiled policy is then a mismatch
    wanted = compiled_hash if authorization is None else authorization.policy_hash
    snapshot = _first(s, select(NetworkPolicySnapshotRow).where(NetworkPolicySnapshotRow.policy_hash == wanted))
    return CriticalFacts(capability, now, None if snapshot is None else _snapshot(snapshot),
                         () if deployment is None else (_deployment(deployment),), authorization, revocation,
                         restricted)


def _valid_holder(value: object) -> str:
    """A testing seam, not a security boundary: the factory must never forward a caller-chosen holder."""
    try:
        if isinstance(value, str) and value != str(uuid.UUID(int=0)) and str(uuid.UUID(value)) == value:
            return value
    except ValueError:
        pass
    raise ContractError("holder_id must be a canonical lowercase non-nil UUID")


class CapabilityRequestGate:
    """One capability, one session. Only `check` exists in this slice. See the module docstring."""

    def __init__(self, engine: Engine, capability: Capability, policy: CapabilityPolicy,
                 expected_deployment: DeploymentIdentity, *, deadline_s: float,
                 holder_id: str | None = None) -> None:
        if not isinstance(engine, Engine):
            raise ContractError("an SQLAlchemy engine is required")
        if engine.dialect.name != "postgresql":  # nothing connects here: only the dialect name is read
            raise ProviderGateUnavailable("the request gate needs PostgreSQL (row locks, database clock)",
                                          request_sent=False)
        if not isinstance(capability, Capability):
            raise ContractError("an exact capability is required")
        if not isinstance(policy, CapabilityPolicy) or activation_readiness(policy):
            raise ContractError("a complete compiled policy is required")
        if policy.capability is not capability:
            raise ContractError("the policy belongs to another capability")
        if not isinstance(expected_deployment, DeploymentIdentity):
            raise ContractError("the expected deployment identity is required")
        if (isinstance(deadline_s, bool) or not isinstance(deadline_s, (int, float)) or not math.isfinite(deadline_s)
                or not 0 < deadline_s <= MAX_DEADLINE_S):
            raise ContractError("deadline_s must be a finite number above 0 and at most the stated ceiling")
        holder = str(uuid.uuid4()) if holder_id is None else _valid_holder(holder_id)
        self._engine = engine
        self._capability = capability
        self._policy = policy
        self._expected = expected_deployment
        self._hash = policy_hash(policy)
        self._key = state_key(capability)
        self._holder = holder
        self._ttl = timedelta(seconds=math.ceil(deadline_s) + MARKER_MARGIN_S)
        self._epoch: int | None = None  # set only after a marker acquisition was committed
        self._ended = False

    @property
    def ended(self) -> bool:
        return self._ended

    def check(self, path: str) -> None:
        if self._ended:
            raise _unsent(SessionLost("this gate session has ended: build a new one", request_sent=False), path)
        try:
            request = AttemptRequest(self._capability, self._policy.provider, self._policy.protocol, path,
                                     self._expected)
        except ContractError:
            raise CapabilityGateRefused(PermissionRefusalCode.INVALID_REQUEST) from None
        if path not in self._policy.endpoints:  # before any database access; the pure contract still re-checks it
            raise CapabilityGateRefused(PermissionRefusalCode.UNKNOWN_ENDPOINT, endpoint=path)
        try:
            epoch = self._attempt(request)
        except PermissionRefusal as exc:
            raise CapabilityGateRefused(exc.code, endpoint=path) from None
        except SessionLost:
            self._ended = True  # expired or displaced: it never resumes
            raise
        except ProviderError as exc:  # the typed restriction and marker refusals
            exc.request_sent = False
            exc.endpoint = exc.endpoint or (path if isinstance(path, str) else None)
            raise
        except UnknownCommitOutcome:  # the marker may or may not be saved: this session can no longer vouch for it
            self._ended = True
            raise _unsent(ProviderGateUnavailable("the marker could not be confirmed saved", request_sent=False),
                          path) from None
        except CorruptHistory:
            raise CapabilityGateRefused(PermissionRefusalCode.CORRUPT_FACTS, endpoint=path) from None
        except AuthorizationOperationError as exc:  # lock or statement timeout, outage, schema mismatch, conflict
            raise _unsent(ProviderGateUnavailable(_DATABASE_TEXT.get(type(exc), _DATABASE_DEFAULT),
                                                  request_sent=False), path) from None
        except Exception:  # an unexpected error: never an authorization refusal, never reused, never hidden
            self._ended = True
            raise
        self._epoch = epoch  # only now: the commit succeeded, so permission is given for a saved marker

    def _attempt(self, request: AttemptRequest) -> int:
        with short_txn(self._engine) as s:
            row = _lock_provider_row(s, self._key)
            now = db_now(s)  # after the lock, from the database
            state = _provider_state(row)
            restricted = effective_restriction(state, now) is not Effective.CLEAR
            facts = _read_facts(s, self._capability, now, restricted, self._hash)
            try:
                check_capability_attempt(self._policy, request, facts)
            except PermissionRefusal as refusal:
                if refusal.code is not PermissionRefusalCode.ACTIVE_RESTRICTION:
                    raise
                authorize_request(state, self._holder, self._epoch, now, self._ttl)  # raises the typed restriction
                raise CapabilityGateRefused(PermissionRefusalCode.CORRUPT_FACTS) from None  # not produced: fail closed
            new = authorize_request(state, self._holder, self._epoch, now, self._ttl)
            row.in_flight_holder, row.in_flight_epoch, row.in_flight_until = (
                new.in_flight_holder, new.in_flight_epoch, new.in_flight_until)
            row.updated_at = now  # nothing else is written: strikes, bans and history stay as they are
            return new.in_flight_epoch

