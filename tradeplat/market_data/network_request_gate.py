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
import logging
import math
import threading
import uuid
from dataclasses import replace
from datetime import datetime, timedelta
from enum import StrEnum
from typing import TYPE_CHECKING, Any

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
from tradeplat.market_data._network_binding_seal import _SEAL, CapabilityBindingSeal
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
    MAX_STRIKES,
    Effective,
    ProviderState,
    SessionLost,
    authorize_request,
    effective_restriction,
    record_restriction,
)
from tradeplat.market_data.provider_state import finish as apply_finish
from tradeplat.market_data.providers.base import (
    GateOutcome,
    ProviderError,
    ProviderGateUnavailable,
    RestrictionKind,
    RetryAfter,
    RetryAfterKind,
)

# The same value as the legacy request gate's marker margin and its deadline ceiling; a test pins both to that gate so
# the two can never drift apart. They are inherited limits, NOT an approved operational policy: the owner decides.
MARKER_MARGIN_S = 30
MAX_DEADLINE_S = 3_600
_REVOKE = "REVOKE"
log = logging.getLogger(__name__)


class GateFinishStatus(StrEnum):
    """What finish() really achieved, read back from `finish_status`. Only RELEASED means a committed release. The
    values mean what the same names mean in the older gate; SKIPPED_BROKEN is new (no cleanup was tried)."""
    NOT_FINISHED = "NOT_FINISHED"
    NOT_HELD = "NOT_HELD"  # this session never held the marker: nothing to release
    KEPT_UNKNOWN = "KEPT_UNKNOWN"  # the outcome was UNKNOWN: the marker stays until it expires, on purpose
    NOT_OWNED = "NOT_OWNED"  # the marker was no longer this session's (or had expired): nothing was changed
    RELEASED = "RELEASED"  # the marker was cleared (and strikes reset for SUCCESS with nothing active), COMMITTED
    FAILED = "FAILED"  # the database failed or its answer is unknown: the marker may stay until it expires
    SKIPPED_BROKEN = "SKIPPED_BROKEN"  # the session was broken: no release was tried, the marker expires by itself

_STATUS_OF = {RestrictionKind.RATE_LIMIT: 429, RestrictionKind.BAN: 418, RestrictionKind.GEO: 451}
_MAX_RETRY_AFTER_S = 999_999_999  # nine ASCII digits: what classify_retry_after accepts as VALID
# The columns a restriction record may write, besides updated_at. The marker columns are never in this list.
RESTRICTION_COLUMNS = ("manual_block", "ban_until", "cooldown_until", "strikes", "last_restriction_kind",
                       "last_http_status", "last_restriction_at", "requested_wait_s")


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


def _full_state(row: Any) -> ProviderState:
    """Every column the restriction policy reads. A value the schema cannot hold is corrupt, never repaired."""
    base = _provider_state(row)
    kind, status, strikes, wait = row.last_restriction_kind, row.last_http_status, row.strikes, row.requested_wait_s
    at = _utc(row.last_restriction_at)
    try:
        last = None if kind is None else RestrictionKind(kind)
    except ValueError:
        raise CorruptHistory() from None
    if (isinstance(strikes, bool) or not isinstance(strikes, int) or not 0 <= strikes <= MAX_STRIKES
            or not (status is None or isinstance(status, int) and not isinstance(status, bool))
            or not (wait is None or isinstance(wait, int) and not isinstance(wait, bool))
            or not (at is None or isinstance(at, datetime) and at.utcoffset() is not None)):
        raise CorruptHistory()
    return replace(base, strikes=strikes, last_kind=last, last_http_status=status, last_restriction_at=at,
                   requested_wait_s=wait)


def _consistent(retry_after: RetryAfter) -> bool:
    seconds = retry_after.seconds
    if retry_after.kind is RetryAfterKind.VALID:
        return isinstance(seconds, int) and not isinstance(seconds, bool) and 1 <= seconds <= _MAX_RETRY_AFTER_S
    return retry_after.kind in (RetryAfterKind.ABSENT, RetryAfterKind.UNREADABLE) and seconds is None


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


if TYPE_CHECKING:
    from tradeplat.market_data.network_factory import PolicyBinding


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
        self._ended = False  # no further check: a lost marker, a broken or a finished session
        self._broken = False  # a failure that makes this session unusable for everything, record() included
        self._finished = False  # finish() has run: terminal, and record() is refused too
        self._finish_status = GateFinishStatus.NOT_FINISHED
        # One lock serializes the whole of check(), record() and finish(), database work included. The row lock in
        # PostgreSQL does not protect these fields. No public method calls another, so it is never re-entered.
        self._lock = threading.Lock()

    @property
    def capability(self) -> str:
        """Read-only identity evidence (C8f-C-B): which capability this gate serves. No I/O, no state."""
        return self._capability.value

    @property
    def policy_hash(self) -> str:
        """Read-only identity evidence: the hash of the compiled policy this gate was built with."""
        return self._hash

    @property
    def ended(self) -> bool:
        return self._ended

    @property
    def finish_status(self) -> GateFinishStatus:
        return self._finish_status

    def check(self, path: str) -> None:
        with self._lock:
            self._check(path)

    def _check(self, path: str) -> None:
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
            self._ended = self._broken = True
            raise _unsent(ProviderGateUnavailable("the marker could not be confirmed saved", request_sent=False),
                          path) from None
        except CorruptHistory:
            raise CapabilityGateRefused(PermissionRefusalCode.CORRUPT_FACTS, endpoint=path) from None
        except AuthorizationOperationError as exc:  # lock or statement timeout, outage, schema mismatch, conflict
            raise _unsent(ProviderGateUnavailable(_DATABASE_TEXT.get(type(exc), _DATABASE_DEFAULT),
                                                  request_sent=False), path) from None
        except Exception:  # an unexpected error: never an authorization refusal, never reused, never hidden
            self._ended = self._broken = True
            raise
        self._epoch = epoch  # only now: the commit succeeded, so permission is given for a saved marker

    def record(self, kind: RestrictionKind, http_status: int, retry_after: RetryAfter) -> None:
        """Save a restriction the provider just reported. Accounting, not authorization: it reads no authorization,
        deployment or policy, needs no marker, and works after a lost marker, an expiry or a revocation, so an observed
        429, 418 or 451 is never dropped. It only extends the stored restriction and never touches the marker. Any
        failure breaks this session for good: it never retries, and the caller must not send again."""
        with self._lock:
            self._record(kind, http_status, retry_after)

    def _record(self, kind: RestrictionKind, http_status: int, retry_after: RetryAfter) -> None:
        if self._finished or self._broken:
            raise ProviderGateUnavailable("this gate session is finished or broken: a restriction cannot be recorded",
                                          request_sent=True)
        try:
            if (not isinstance(kind, RestrictionKind) or isinstance(http_status, bool)
                    or not isinstance(http_status, int) or _STATUS_OF[kind] != http_status
                    or not isinstance(retry_after, RetryAfter) or not _consistent(retry_after)):
                raise ContractError("a valid restriction kind, status and retry-after are required")
            self._save_restriction(kind, http_status, retry_after)
        except UnknownCommitOutcome:  # saved or not: it is not known, and it is never retried here
            self._ended = self._broken = True
            raise ProviderGateUnavailable("a restriction could not be confirmed saved", request_sent=True) from None
        except CorruptHistory:
            self._ended = self._broken = True
            raise ProviderGateUnavailable("a restriction could not be saved: the stored state is unreadable",
                                          request_sent=True) from None
        except AuthorizationOperationError as exc:
            self._ended = self._broken = True
            raise ProviderGateUnavailable("a restriction could not be saved: "
                                          + _DATABASE_TEXT.get(type(exc), _DATABASE_DEFAULT),
                                          request_sent=True) from None
        except Exception:  # invalid input or a bug: never disguised as a provider restriction
            self._ended = self._broken = True
            raise

    def finish(self, outcome: GateOutcome) -> None:
        """End this session. SUCCESS and FAILED release the marker only if it is still this session's and live (and
        SUCCESS resets strikes only when nothing is active); UNKNOWN keeps it until it expires. Cleanup never raises
        (it is meant for a finally block and must not hide the caller's own error) and is never retried: read the
        result from `finish_status`. Call it only after the last request and its record() have completed: once it has
        run, check() and record() are refused. An invalid argument changes nothing and may be corrected and retried."""
        if not isinstance(outcome, GateOutcome):
            raise ValueError("finish needs a GateOutcome")
        with self._lock:
            if self._finished:
                return  # idempotent: the first result stands
            self._finished = self._ended = True
            if self._broken:
                self._finish_status = GateFinishStatus.SKIPPED_BROKEN
            elif self._epoch is None:
                self._finish_status = GateFinishStatus.NOT_HELD
            elif outcome is GateOutcome.UNKNOWN:
                self._finish_status = GateFinishStatus.KEPT_UNKNOWN
            else:
                try:
                    released = self._release(self._epoch, outcome)
                except Exception as exc:  # noqa: BLE001  (cleanup must not replace the caller's own exception)
                    log.warning("capability gate finish FAILED (%s): the marker was not confirmed released and "
                                "stays until it expires", type(exc).__name__)
                    self._finish_status = GateFinishStatus.FAILED
                else:
                    self._finish_status = GateFinishStatus.RELEASED if released else GateFinishStatus.NOT_OWNED

    def _release(self, epoch: int, outcome: GateOutcome) -> bool:
        with short_txn(self._engine) as s:
            row = _lock_provider_row(s, self._key)
            now = db_now(s)  # after the lock, from the database
            old = _full_state(row)
            new = apply_finish(old, self._holder, epoch, outcome, now)
            if new == old:
                return False  # not ours, expired or replaced: nothing is written, not even updated_at
            row.in_flight_holder, row.in_flight_until = new.in_flight_holder, new.in_flight_until
            if new.strikes != old.strikes:
                row.strikes = new.strikes
            row.updated_at = now
            return True

    def _save_restriction(self, kind: RestrictionKind, http_status: int, retry_after: RetryAfter) -> None:
        with short_txn(self._engine) as s:
            row = _lock_provider_row(s, self._key)
            now = db_now(s)  # after the lock, from the database
            old = _full_state(row)
            new = record_restriction(old, kind, http_status, retry_after, now)
            values = dict(zip(RESTRICTION_COLUMNS, (
                new.manual_block, new.ban_until, new.cooldown_until, new.strikes,
                None if new.last_kind is None else new.last_kind.value, new.last_http_status,
                new.last_restriction_at, new.requested_wait_s), strict=True))
            for column, value in values.items():
                if getattr(row, column) != value:  # only what the policy changed
                    setattr(row, column, value)
            row.updated_at = now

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


def _mint_binding_seal(gate: object, binding: PolicyBinding,
                              http_policy: Any) -> CapabilityBindingSeal:
    """The ONLY place a binding seal is made (C8f-C-B). It needs the exact gate class, which no other module may
    import. It lifts nothing: the HTTP client still refuses every transport that is not a mock.
    The gate's marker lifetime must come from the client's deadline, or the send-by guard is meaningless."""
    if type(gate) is not CapabilityRequestGate:  # exact type: a subclass, a fake or the legacy gate is refused
        raise ContractError("an exact CapabilityRequestGate is required")
    if binding.capability.value != gate.capability or binding.policy_hash != gate.policy_hash:
        raise ContractError("the binding does not describe this gate")
    if gate._ttl != timedelta(seconds=math.ceil(http_policy.deadline_s) + MARKER_MARGIN_S):
        raise ContractError("the gate and the client must use the same deadline")
    return CapabilityBindingSeal(capability=gate.capability, policy_hash=gate.policy_hash, host=binding.host,
                                     endpoints=tuple(sorted(binding.endpoints)), http_policy=http_policy, gate=gate,
                                     seal=_SEAL)
