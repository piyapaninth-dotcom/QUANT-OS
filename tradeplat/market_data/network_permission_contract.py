"""Pure request-permission composition (M2-C8e-5b). NOTHING here enables the network and nothing here is a gate.

`check_capability_attempt` does the request-specific checks (exact capability, provider, protocol, endpoint, a complete
compiled policy) and then DELEGATES every persisted-authorization rule (deployment, snapshot integrity, revocation,
expiry, restriction) to `verify_permission_critical`, which stays the one authoritative verifier. No rule of that
verifier is copied here, and `evaluate()` in the capability contract is a separate whole-history evaluator that is left
as it is: the two use different evidence and may rank refusals differently.

The result is EVIDENCE that the supplied facts are consistent at the supplied database time. It is not permission: a
later gate still has to lock the capability's row, commit its own record and only then let one request go. The
result has no truth value on purpose, carries no token and is never reusable. This module reads no database, clock,
environment or file, and makes no network call.
"""
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from types import MappingProxyType

from tradeplat.market_data.network_authorization_contract import (
    ActiveRestriction,
    AuthorizationOperationError,
    CorruptHistory,
    CriticalFacts,
    ExpiredAuthorization,
    IncompletePolicy,
    MissingAuthorization,
    MissingDeployment,
    MissingPolicy,
    PolicyMismatch,
    RevokedAuthorization,
    WrongDeployment,
    verify_permission_critical,
)
from tradeplat.market_data.network_capabilities import (
    MAX_ENDPOINT_LENGTH,
    PROTOCOL_OF,
    PROVIDER_OF,
    Capability,
    CapabilityPolicy,
    ContractError,
    DeploymentIdentity,
    activation_readiness,
    policy_hash,
)


class PermissionRefusalCode(StrEnum):
    INVALID_REQUEST = "INVALID_REQUEST"
    INCOMPLETE_POLICY = "INCOMPLETE_POLICY"
    WRONG_CAPABILITY = "WRONG_CAPABILITY"
    WRONG_PROVIDER = "WRONG_PROVIDER"
    WRONG_PROTOCOL = "WRONG_PROTOCOL"
    UNKNOWN_ENDPOINT = "UNKNOWN_ENDPOINT"
    POLICY_MISMATCH = "POLICY_MISMATCH"
    MISSING_POLICY = "MISSING_POLICY"
    MISSING_DEPLOYMENT = "MISSING_DEPLOYMENT"
    WRONG_DEPLOYMENT = "WRONG_DEPLOYMENT"
    MISSING_AUTHORIZATION = "MISSING_AUTHORIZATION"
    EXPIRED = "EXPIRED"
    REVOKED = "REVOKED"
    ACTIVE_RESTRICTION = "ACTIVE_RESTRICTION"
    CORRUPT_FACTS = "CORRUPT_FACTS"


# fixed text per code: no URL, SQL, credential, payload or driver message ever reaches an error
MESSAGES: MappingProxyType[PermissionRefusalCode, str] = MappingProxyType({
    PermissionRefusalCode.INVALID_REQUEST: "the request is not a valid capability attempt",
    PermissionRefusalCode.INCOMPLETE_POLICY: "the compiled policy is not complete enough to be used",
    PermissionRefusalCode.WRONG_CAPABILITY: "the request, policy or facts belong to another capability",
    PermissionRefusalCode.WRONG_PROVIDER: "the provider does not belong to this capability",
    PermissionRefusalCode.WRONG_PROTOCOL: "the protocol does not belong to this capability",
    PermissionRefusalCode.UNKNOWN_ENDPOINT: "the endpoint is not in the compiled policy",
    PermissionRefusalCode.POLICY_MISMATCH: "the compiled policy differs from the authorized policy",
    PermissionRefusalCode.MISSING_POLICY: "the authorized policy snapshot is not stored",
    PermissionRefusalCode.MISSING_DEPLOYMENT: "no deployment identity is provisioned",
    PermissionRefusalCode.WRONG_DEPLOYMENT: "the deployment is not the expected one",
    PermissionRefusalCode.MISSING_AUTHORIZATION: "there is no valid authorization for this capability",
    PermissionRefusalCode.EXPIRED: "the authorization has expired",
    PermissionRefusalCode.REVOKED: "the authorization was revoked",
    PermissionRefusalCode.ACTIVE_RESTRICTION: "a provider restriction is active",
    PermissionRefusalCode.CORRUPT_FACTS: "the supplied facts are corrupt, contradictory or unreadable",
})

# the verifier's typed errors -> our codes. A typed verifier error that is not listed still refuses (CORRUPT_FACTS).
_CODE_OF: MappingProxyType[type, PermissionRefusalCode] = MappingProxyType({
    MissingPolicy: PermissionRefusalCode.MISSING_POLICY, PolicyMismatch: PermissionRefusalCode.POLICY_MISMATCH,
    IncompletePolicy: PermissionRefusalCode.INCOMPLETE_POLICY,
    MissingDeployment: PermissionRefusalCode.MISSING_DEPLOYMENT,
    WrongDeployment: PermissionRefusalCode.WRONG_DEPLOYMENT,
    MissingAuthorization: PermissionRefusalCode.MISSING_AUTHORIZATION,
    ExpiredAuthorization: PermissionRefusalCode.EXPIRED, RevokedAuthorization: PermissionRefusalCode.REVOKED,
    ActiveRestriction: PermissionRefusalCode.ACTIVE_RESTRICTION, CorruptHistory: PermissionRefusalCode.CORRUPT_FACTS})

# only a restriction can clear by itself; everything else needs a person (the verifier's own rule). That does NOT make
# every restriction retryable: this pure code cannot tell a manual block (operator clearance) from a ban or a cooldown,
# so a gate must read the provider state itself and keep those three apart.
_TEMPORARY = frozenset({PermissionRefusalCode.ACTIVE_RESTRICTION})


class PermissionRefusal(Exception):  # noqa: N818  (a named contract term, like AuthorizationRefusal)
    """A refusal with a fixed message. It never proves anything and never wraps another exception's text."""

    def __init__(self, code: PermissionRefusalCode) -> None:
        super().__init__(MESSAGES[code])
        self.code = code
        self.requires_operator = code not in _TEMPORARY


@dataclass(frozen=True)
class AttemptRequest:
    """What one attempt asks for. Provider and protocol are stated (not derived) so a mismatch can be refused."""
    capability: Capability
    provider: str
    protocol: str
    endpoint: str
    expected_deployment: DeploymentIdentity

    def __post_init__(self) -> None:
        if (not isinstance(self.capability, Capability) or not isinstance(self.provider, str)
                or not isinstance(self.protocol, str) or not isinstance(self.endpoint, str)
                or not 0 < len(self.endpoint) <= MAX_ENDPOINT_LENGTH
                or not isinstance(self.expected_deployment, DeploymentIdentity)):
            raise ContractError("an attempt request needs a capability, provider, protocol, endpoint and deployment")


@dataclass(frozen=True)
class AttemptVerification:
    """EVIDENCE that the facts passed pure validation at `observed_at`. Not permission, not a token, not reusable."""
    capability: Capability
    endpoint: str
    policy_hash: str
    epoch: int
    observed_at: datetime
    expires_at: datetime

    def __bool__(self) -> bool:
        raise TypeError("an attempt verification has no truth value: it is evidence, not permission")


def check_capability_attempt(policy: CapabilityPolicy, request: AttemptRequest,
                             facts: CriticalFacts) -> AttemptVerification:
    """Request-specific checks first, then the authoritative verifier. Raises PermissionRefusal and nothing else for
    a refusal; a programming error (anything that is not a typed verifier error) is NOT turned into a refusal."""
    if not isinstance(request, AttemptRequest):
        raise PermissionRefusal(PermissionRefusalCode.INVALID_REQUEST)
    if activation_readiness(policy):  # also covers "not a policy" and a structurally invalid one
        raise PermissionRefusal(PermissionRefusalCode.INCOMPLETE_POLICY)
    if request.capability is not policy.capability:
        raise PermissionRefusal(PermissionRefusalCode.WRONG_CAPABILITY)
    if request.provider != PROVIDER_OF[request.capability]:
        raise PermissionRefusal(PermissionRefusalCode.WRONG_PROVIDER)
    if request.protocol != PROTOCOL_OF[request.capability]:
        raise PermissionRefusal(PermissionRefusalCode.WRONG_PROTOCOL)
    if request.endpoint not in policy.endpoints:  # exact: the policy holds canonical paths only
        raise PermissionRefusal(PermissionRefusalCode.UNKNOWN_ENDPOINT)
    if not isinstance(facts, CriticalFacts):
        raise PermissionRefusal(PermissionRefusalCode.CORRUPT_FACTS)
    if facts.capability is not request.capability:
        raise PermissionRefusal(PermissionRefusalCode.WRONG_CAPABILITY)
    compiled_hash = policy_hash(policy)  # derived here, never supplied
    refused: PermissionRefusalCode | None = None
    try:
        verified = verify_permission_critical(facts, expected=request.expected_deployment, compiled_hash=compiled_hash)
    except AuthorizationOperationError as exc:
        refused = _CODE_OF.get(type(exc), PermissionRefusalCode.CORRUPT_FACTS)
    if refused is not None:  # raised outside the handler: the verifier's exception is neither chained nor kept
        raise PermissionRefusal(refused)
    return AttemptVerification(verified.capability, request.endpoint, compiled_hash, verified.epoch, facts.now,
                               verified.expires_at)
