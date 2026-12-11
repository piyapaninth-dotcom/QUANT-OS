"""Pure contract for future real-network permissions (M2-C8c, D-026 proposal). NOTHING here enables the network.

What it is: immutable capability policies, a deterministic canonical form and hash, and a pure evaluator that turns
caller-supplied FACTS into allowed / refused. What it is not: a gate. It reads no database, clock, environment or
file, opens no socket and is imported by no transport. A valid policy alone never authorizes anything.

Three capabilities, exact lowercase ids, no alias, no wildcard, no inheritance. A policy may be structurally valid yet
not activatable (empty allowlists, unset limits are `None`, never an invented zero): `validate_policy` checks structure,
`activation_readiness` lists what is still missing.

A deployment identity is an identity CHECK (wrong database), not a secret: whoever can read both the expected value and
the database can reproduce the comparison, and it cannot detect a restored older copy of the same database. Epochs are
only required to be positive and strictly increasing; gaplessness is NOT promised here.
"""
import hashlib
import json
import re
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Any

SCHEMA_VERSION = 1
MAX_INT = 2_147_483_647
MAX_CANONICAL_BYTES = 4_096
MAX_HOSTS = 16
MAX_ENDPOINTS = 64
MAX_ENDPOINT_LENGTH = 200

_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
_HOST = re.compile(rf"(?:{_LABEL}\.)+[a-z](?:[a-z0-9-]{{0,61}}[a-z0-9])?")  # an alphabetic last label: no IP address
_SEGMENT = r"[A-Za-z0-9._@-]+"
_ENDPOINT = re.compile(rf"/{_SEGMENT}(?:/{_SEGMENT})*")
_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_NIL = "00000000-0000-0000-0000-000000000000"
_HASH = re.compile(r"[0-9a-f]{64}")


class ContractError(ValueError):
    """A value that breaks the contract. Messages never contain a credential or a connection string."""


class Capability(StrEnum):
    BINANCE_REST_PUBLIC = "binance_rest_public"
    COINGECKO_REST_METADATA = "coingecko_rest_metadata"
    BINANCE_WS_NOTIFY = "binance_ws_notify"


PROVIDER_OF = {Capability.BINANCE_REST_PUBLIC: "binance", Capability.COINGECKO_REST_METADATA: "coingecko",
               Capability.BINANCE_WS_NOTIFY: "binance"}
PROTOCOL_OF = {Capability.BINANCE_REST_PUBLIC: "https", Capability.COINGECKO_REST_METADATA: "https",
               Capability.BINANCE_WS_NOTIFY: "wss"}


def parse_capability(text: object) -> Capability:
    """Exact, case-sensitive match. No trimming, no alias, no conversion from an exchange or a trading mode."""
    if not isinstance(text, str) or text not in {c.value for c in Capability}:
        raise ContractError("unknown capability")
    return Capability(text)


class RefusalCode(StrEnum):
    UNKNOWN_CAPABILITY = "UNKNOWN_CAPABILITY"
    WRONG_PROVIDER = "WRONG_PROVIDER"
    WRONG_DEPLOYMENT = "WRONG_DEPLOYMENT"
    WRONG_DATABASE = "WRONG_DATABASE"
    POLICY_MISMATCH = "POLICY_MISMATCH"
    MISSING_AUTHORIZATION = "MISSING_AUTHORIZATION"
    NOT_YET_VALID = "NOT_YET_VALID"
    EXPIRED = "EXPIRED"
    REVOKED = "REVOKED"
    ACTIVE_RESTRICTION = "ACTIVE_RESTRICTION"
    CORRUPT_HISTORY = "CORRUPT_HISTORY"
    DATABASE_UNAVAILABLE = "DATABASE_UNAVAILABLE"
    UNKNOWN_COMMIT = "UNKNOWN_COMMIT"
    RESTORE_UNCERTAIN = "RESTORE_UNCERTAIN"
    ENDPOINT_NOT_ALLOWED = "ENDPOINT_NOT_ALLOWED"
    POLICY_INCOMPLETE = "POLICY_INCOMPLETE"


REFUSAL_MESSAGES: dict[RefusalCode, str] = {
    RefusalCode.UNKNOWN_CAPABILITY: "the capability is unknown",
    RefusalCode.WRONG_PROVIDER: "the authorization belongs to another provider",
    RefusalCode.WRONG_DEPLOYMENT: "the authorization belongs to another deployment",
    RefusalCode.WRONG_DATABASE: "the store is not the expected database",
    RefusalCode.POLICY_MISMATCH: "the policy differs from the authorized policy",
    RefusalCode.MISSING_AUTHORIZATION: "there is no authorization for this capability",
    RefusalCode.NOT_YET_VALID: "the authorization is not valid yet",
    RefusalCode.EXPIRED: "the authorization has expired",
    RefusalCode.REVOKED: "the authorization was revoked",
    RefusalCode.ACTIVE_RESTRICTION: "a provider restriction is active",
    RefusalCode.CORRUPT_HISTORY: "the authorization history is corrupt or unreadable",
    RefusalCode.DATABASE_UNAVAILABLE: "the store could not be read",
    RefusalCode.UNKNOWN_COMMIT: "an earlier commit outcome is unknown",
    RefusalCode.RESTORE_UNCERTAIN: "the store may have been restored from an older copy",
    RefusalCode.ENDPOINT_NOT_ALLOWED: "the endpoint is not in the approved set",
    RefusalCode.POLICY_INCOMPLETE: "the policy is not ready for activation",
}


# --- policy ---

@dataclass(frozen=True, kw_only=True)
class CapabilityPolicy:
    schema_version: int
    capability: Capability
    provider: str
    protocol: str
    hosts: tuple[str, ...]
    endpoints: tuple[str, ...]
    budget_per_min: int | None = None  # None = not configured (never an invented zero)
    request_timeout_ms: int | None = None
    connect_timeout_ms: int | None = None
    max_body_bytes: int | None = None
    max_lifetime_s: int | None = None


_FIELDS = ("schema_version", "capability", "provider", "protocol", "hosts", "endpoints", "budget_per_min",
           "request_timeout_ms", "connect_timeout_ms", "max_body_bytes", "max_lifetime_s")
_LIMITS = ("budget_per_min", "request_timeout_ms", "connect_timeout_ms", "max_body_bytes", "max_lifetime_s")


def _allowlist(name: str, values: object, pattern: re.Pattern[str], limit: int, longest: int) -> None:
    if not isinstance(values, tuple) or len(values) > limit:
        raise ContractError(f"{name} must be a tuple of at most {limit} entries")
    for v in values:
        if not isinstance(v, str) or len(v) > longest or not pattern.fullmatch(v) or ".." in v:
            raise ContractError(f"{name} holds an entry that is not in canonical form")
    if values != tuple(sorted(set(values))):
        raise ContractError(f"{name} must be sorted and without duplicates")


def validate_policy(policy: object) -> CapabilityPolicy:
    """Structure only. A policy that passes is not thereby activatable and authorizes nothing."""
    if not isinstance(policy, CapabilityPolicy):
        raise ContractError("not a CapabilityPolicy")
    version = policy.schema_version
    if isinstance(version, bool) or not isinstance(version, int) or version != SCHEMA_VERSION:
        raise ContractError("unknown schema version")
    if not isinstance(policy.capability, Capability):
        raise ContractError("unknown capability")
    if policy.provider != PROVIDER_OF[policy.capability] or policy.protocol != PROTOCOL_OF[policy.capability]:
        raise ContractError("provider or protocol does not belong to this capability")
    _allowlist("hosts", policy.hosts, _HOST, MAX_HOSTS, 253)
    _allowlist("endpoints", policy.endpoints, _ENDPOINT, MAX_ENDPOINTS, MAX_ENDPOINT_LENGTH)
    for name in _LIMITS:
        value = getattr(policy, name)
        if value is not None and (isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= MAX_INT):
            raise ContractError(f"{name} must be unset or a whole number from 1 to {MAX_INT}")
    return policy


class Readiness(StrEnum):
    INVALID_POLICY = "INVALID_POLICY"
    NO_HOSTS = "NO_HOSTS"
    NO_ENDPOINTS = "NO_ENDPOINTS"
    NO_BUDGET = "NO_BUDGET"
    NO_TIMEOUT = "NO_TIMEOUT"
    NO_BODY_CAP = "NO_BODY_CAP"
    NO_LIFETIME = "NO_LIFETIME"


def activation_readiness(policy: object) -> tuple[Readiness, ...]:
    """What still blocks activation. An empty result means the policy is complete, NOT that anything is authorized."""
    try:
        p = validate_policy(policy)
    except ContractError:
        return (Readiness.INVALID_POLICY,)
    missing = (
        (not p.hosts, Readiness.NO_HOSTS), (not p.endpoints, Readiness.NO_ENDPOINTS),
        (p.budget_per_min is None, Readiness.NO_BUDGET),
        (p.request_timeout_ms is None or p.connect_timeout_ms is None, Readiness.NO_TIMEOUT),
        (p.max_body_bytes is None, Readiness.NO_BODY_CAP), (p.max_lifetime_s is None, Readiness.NO_LIFETIME))
    return tuple(reason for absent, reason in missing if absent)


# --- canonical form and hash ---

def _canonical_dict(p: CapabilityPolicy) -> dict[str, Any]:
    return {"schema_version": p.schema_version, "capability": p.capability.value, "provider": p.provider,
            "protocol": p.protocol, "hosts": list(p.hosts), "endpoints": list(p.endpoints),
            **{name: getattr(p, name) for name in _LIMITS}}


def policy_to_canonical(policy: CapabilityPolicy) -> bytes:
    p = validate_policy(policy)
    return json.dumps(_canonical_dict(p), sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii")


def policy_hash(policy: CapabilityPolicy) -> str:
    return hashlib.sha256(policy_to_canonical(policy)).hexdigest()


def _no_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    keys = [k for k, _ in pairs]
    if len(keys) != len(set(keys)):
        raise ValueError("duplicate key")
    return dict(pairs)


def _refuse_number(text: str) -> Any:
    raise ValueError(f"number or constant {text!r} is not allowed")


def policy_from_canonical(data: bytes) -> CapabilityPolicy:
    """Decode, validate, re-encode and require byte equality: anything not already canonical is refused."""
    if not isinstance(data, bytes) or len(data) > MAX_CANONICAL_BYTES:
        raise ContractError("canonical policy must be bytes of at most 4096")
    try:
        obj = json.loads(data.decode("utf-8"), object_pairs_hook=_no_duplicates, parse_float=_refuse_number,
                         parse_constant=_refuse_number)
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise ContractError("canonical policy is not valid JSON of the documented kind") from exc
    if not isinstance(obj, dict) or set(obj) != set(_FIELDS):
        raise ContractError("canonical policy has missing or extra fields")
    if not isinstance(obj["capability"], str) or not all(isinstance(obj[k], list) for k in ("hosts", "endpoints")):
        raise ContractError("canonical policy has a field of the wrong type")
    policy = CapabilityPolicy(
        schema_version=obj["schema_version"], capability=parse_capability(obj["capability"]),
        provider=obj["provider"], protocol=obj["protocol"], hosts=tuple(obj["hosts"]),
        endpoints=tuple(obj["endpoints"]), **{name: obj[name] for name in _LIMITS})
    if policy_to_canonical(policy) != data:
        raise ContractError("canonical policy is not in canonical form")
    return policy


# --- authorization types ---

@dataclass(frozen=True)
class DeploymentIdentity:
    value: str

    def __post_init__(self) -> None:
        if not isinstance(self.value, str) or not _UUID.fullmatch(self.value) or self.value == _NIL:
            raise ContractError("deployment identity must be a lowercase non-nil UUID text")


@dataclass(frozen=True, order=True)
class AuthorizationEpoch:
    value: int

    def __post_init__(self) -> None:
        if isinstance(self.value, bool) or not isinstance(self.value, int) or not 1 <= self.value <= 2**63 - 1:
            raise ContractError("an authorization epoch is a positive integer")


def epochs_valid(epochs: object) -> bool:
    """Non-empty, each a valid epoch, strictly increasing (so no duplicate and no regression). Gaps are allowed."""
    if not isinstance(epochs, tuple) or not epochs:
        return False
    try:
        values = [AuthorizationEpoch(e).value for e in epochs]
    except ContractError:
        return False
    return all(a < b for a, b in zip(values, values[1:], strict=False))


def _aware(value: object) -> bool:
    return isinstance(value, datetime) and value.tzinfo is not None and value.utcoffset() is not None


@dataclass(frozen=True)
class AuthorizationRequest:
    capability: Capability
    policy_hash: str
    deployment: DeploymentIdentity
    endpoint: str
    now: datetime  # supplied by the caller from the DATABASE clock; this module reads no clock

    def __post_init__(self) -> None:
        if not isinstance(self.capability, Capability):
            raise ContractError("unknown capability")
        if not isinstance(self.policy_hash, str) or not _HASH.fullmatch(self.policy_hash):
            raise ContractError("policy hash must be 64 lowercase hex characters")
        if not isinstance(self.deployment, DeploymentIdentity):
            raise ContractError("deployment must be a DeploymentIdentity")
        if not isinstance(self.endpoint, str) or not 0 < len(self.endpoint) <= MAX_ENDPOINT_LENGTH:
            raise ContractError("endpoint must be a short text")
        if not _aware(self.now):
            raise ContractError("the decision time must be timezone-aware")


class StoreCondition(StrEnum):
    """What the caller learned about the store before it had any facts. Anything but OK refuses."""
    OK = "OK"
    DATABASE_UNAVAILABLE = "DATABASE_UNAVAILABLE"
    UNKNOWN_COMMIT = "UNKNOWN_COMMIT"
    RESTORE_UNCERTAIN = "RESTORE_UNCERTAIN"
    WRONG_DATABASE = "WRONG_DATABASE"
    CORRUPT_HISTORY = "CORRUPT_HISTORY"


@dataclass(frozen=True, kw_only=True)
class AuthorizationFacts:
    """What a store reports about the newest authorization. Deliberately NOT validated on construction: stored data
    can be corrupt, and the evaluator must refuse it instead of the loader crashing."""
    capability: Capability
    provider: str
    deployment: DeploymentIdentity
    policy_hash: str
    epochs: tuple[int, ...]  # every epoch stored for the capability, oldest first; the last one is the live one
    not_before: datetime
    expires_at: datetime
    revoked: bool
    restricted: bool


@dataclass(frozen=True)
class AuthorizationDecision:
    allowed: bool
    code: RefusalCode | None = None
    epoch: int | None = None
    expires_at: datetime | None = None

    def __bool__(self) -> bool:
        raise TypeError("test `.allowed` explicitly: a decision has no truth value")

    def require(self) -> AuthorizationDecision:
        if not self.allowed:
            raise AuthorizationRefusal(self.code or RefusalCode.CORRUPT_HISTORY)
        return self


class AuthorizationRefusal(Exception):  # noqa: N818  (a named contract term)
    def __init__(self, code: RefusalCode) -> None:
        super().__init__(REFUSAL_MESSAGES[code])
        self.code = code


_CONDITION_CODE = {
    StoreCondition.DATABASE_UNAVAILABLE: RefusalCode.DATABASE_UNAVAILABLE,
    StoreCondition.UNKNOWN_COMMIT: RefusalCode.UNKNOWN_COMMIT,
    StoreCondition.RESTORE_UNCERTAIN: RefusalCode.RESTORE_UNCERTAIN,
    StoreCondition.WRONG_DATABASE: RefusalCode.WRONG_DATABASE,
    StoreCondition.CORRUPT_HISTORY: RefusalCode.CORRUPT_HISTORY,
}


def _refusal(policy: object, request: object, facts: object, condition: object) -> RefusalCode | None:
    if condition is not StoreCondition.OK:
        if isinstance(condition, StoreCondition):
            return _CONDITION_CODE[condition]
        return RefusalCode.CORRUPT_HISTORY
    if not isinstance(request, AuthorizationRequest):
        return RefusalCode.UNKNOWN_CAPABILITY
    if not isinstance(policy, CapabilityPolicy) or activation_readiness(policy):
        return RefusalCode.POLICY_INCOMPLETE
    if request.capability is not policy.capability:
        return RefusalCode.POLICY_MISMATCH
    wanted = policy_hash(policy)
    if request.policy_hash != wanted:
        return RefusalCode.POLICY_MISMATCH
    if facts is None:
        return RefusalCode.MISSING_AUTHORIZATION
    if not isinstance(facts, AuthorizationFacts):
        return RefusalCode.CORRUPT_HISTORY
    if facts.capability is not policy.capability:
        return RefusalCode.MISSING_AUTHORIZATION  # an authorization for another capability is none for this one
    if facts.provider != policy.provider:
        return RefusalCode.WRONG_PROVIDER
    if facts.policy_hash != wanted:
        return RefusalCode.POLICY_MISMATCH
    if facts.deployment != request.deployment:
        return RefusalCode.WRONG_DEPLOYMENT
    if (not epochs_valid(facts.epochs) or not _aware(facts.not_before) or not _aware(facts.expires_at)
            or facts.expires_at <= facts.not_before or not isinstance(facts.revoked, bool)
            or not isinstance(facts.restricted, bool)
            or (policy.max_lifetime_s is not None
                and (facts.expires_at - facts.not_before).total_seconds() > policy.max_lifetime_s)):
        return RefusalCode.CORRUPT_HISTORY
    if facts.revoked:
        return RefusalCode.REVOKED
    if request.now < facts.not_before:
        return RefusalCode.NOT_YET_VALID
    if request.now >= facts.expires_at:
        return RefusalCode.EXPIRED
    if facts.restricted:
        return RefusalCode.ACTIVE_RESTRICTION
    if request.endpoint not in policy.endpoints:
        return RefusalCode.ENDPOINT_NOT_ALLOWED
    return None


def evaluate(policy: CapabilityPolicy, request: AuthorizationRequest, facts: AuthorizationFacts | None,
             condition: StoreCondition = StoreCondition.OK) -> AuthorizationDecision:
    """Pure and fail-closed: any unknown, missing or contradictory fact refuses. It is NOT a real-network gate."""
    try:
        code = _refusal(policy, request, facts, condition)
    except (TypeError, ValueError, AttributeError, OverflowError):
        code = RefusalCode.CORRUPT_HISTORY
    if code is not None or facts is None:
        return AuthorizationDecision(allowed=False, code=code or RefusalCode.CORRUPT_HISTORY)
    return AuthorizationDecision(allowed=True, epoch=facts.epochs[-1], expires_at=facts.expires_at)
