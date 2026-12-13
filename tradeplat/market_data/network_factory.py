"""The disabled foundation of a future real-network factory (M2-C8f-B-B). It validates configuration and cannot do more.

What exists here: typed configuration, an immutable policy binding, an explicit budget unit, a pure table that turns an
observed request event into a gate outcome, and ONE entry point that always refuses. What does not exist, by design:
any transport, gate, database access, socket, environment lookup, enabled branch or Boolean switch. A caller cannot
supply a gate, a URL, an engine or a flag, because no function here accepts one.

A PolicyBinding is configuration evidence. It is NOT permission: permission comes only from the database, verified by
the capability gate on every single attempt, in a later and separately reviewed slice. A matching deployment identity
is an identity check, not a secret and not protection against a restored database.
"""
from collections.abc import Collection
from dataclasses import dataclass
from enum import StrEnum
from typing import NoReturn

from tradeplat.market_data.network_capabilities import (
    Capability,
    CapabilityPolicy,
    ContractError,
    DeploymentIdentity,
    activation_readiness,
    policy_hash,
    validate_policy,
)
from tradeplat.market_data.providers.base import GateOutcome, ProviderGateUnavailable


class RealNetworkRefused(ProviderGateUnavailable):
    """Real-network access is not available in this build. One fixed text, whatever was asked, and never a request."""

    MESSAGE = "real-network access is disabled: this build has no enabled construction path"

    def __init__(self) -> None:
        super().__init__(self.MESSAGE, request_sent=False)


class BudgetModel(StrEnum):
    """What the policy's budget_per_min counts. Never chosen for a capability and never converted into the other unit:
    the product owner decides it, and an unchosen unit is a refusal. Naming one is not approval of any rate."""
    REQUEST_COUNT = "REQUEST_COUNT"
    WEIGHTED_REQUEST = "WEIGHTED_REQUEST"


@dataclass(frozen=True, kw_only=True)
class FactoryConfig:
    """Exact, already-typed input. A plain UUID text, a gate, a URL, an engine, a transport, a flag or a credential has
    no field here and is not accepted."""
    capability: Capability
    policy: CapabilityPolicy
    expected_deployment: DeploymentIdentity
    host: str
    budget_model: BudgetModel

    def __post_init__(self) -> None:
        if not isinstance(self.capability, Capability):
            raise ContractError("capability must be a Capability")
        if not isinstance(self.policy, CapabilityPolicy):
            raise ContractError("policy must be a CapabilityPolicy")
        if not isinstance(self.expected_deployment, DeploymentIdentity):
            raise ContractError("expected_deployment must be a DeploymentIdentity")
        if not isinstance(self.host, str):
            raise ContractError("host must be text")
        if not isinstance(self.budget_model, BudgetModel):
            raise ContractError("budget_model must be a BudgetModel")


@dataclass(frozen=True, kw_only=True)
class PolicyBinding:
    """The settings a later transport would be built from, every limit copied from the compiled policy. Evidence that
    a configuration is internally consistent, nothing more: no rate, weight or budget unit in it is approved."""
    capability: Capability
    policy_hash: str
    host: str
    endpoints: tuple[str, ...]
    budget_model: BudgetModel
    budget_per_min: int
    request_timeout_ms: int
    connect_timeout_ms: int
    max_body_bytes: int
    max_lifetime_s: int


def _entries(name: str, values: object) -> list[str]:
    if isinstance(values, str) or not isinstance(values, Collection) or not values:
        raise ContractError(f"{name} must be a non-empty collection of text")
    items = list(values)
    if any(not isinstance(v, str) for v in items) or len(set(items)) != len(items):
        raise ContractError(f"{name} must hold distinct text entries")
    return items


def _positive(value: int | None) -> int:
    if value is None or isinstance(value, bool) or value <= 0:
        raise ContractError("every limit must be a positive whole number")
    return value


def bind_policy(config: FactoryConfig, code_hosts: Collection[str], code_endpoints: Collection[str]) -> PolicyBinding:
    """Check that the compiled policy and the hosts and endpoints written in code agree exactly. Pure: no database, no
    network, no clock. The code lists are arguments so that this module imports no provider or transport code."""
    if not isinstance(config, FactoryConfig):
        raise ContractError("a FactoryConfig is required")
    hosts, endpoints = _entries("code_hosts", code_hosts), _entries("code_endpoints", code_endpoints)
    policy = validate_policy(config.policy)  # structure only; raises ContractError
    if activation_readiness(policy):
        raise ContractError("the policy is not complete")
    if policy.capability is not config.capability:
        raise ContractError("the policy belongs to another capability")
    if config.host not in policy.hosts or config.host not in hosts:
        raise ContractError("the host is not in both the policy and the code allowlist")
    if sorted(endpoints) != list(policy.endpoints):
        raise ContractError("the policy endpoints differ from the endpoints in code")
    budget, request_ms, connect_ms, body, lifetime = (  # readiness already holds; each is checked again anyway
        _positive(v) for v in (policy.budget_per_min, policy.request_timeout_ms, policy.connect_timeout_ms,
                               policy.max_body_bytes, policy.max_lifetime_s))
    return PolicyBinding(
        capability=config.capability, policy_hash=policy_hash(policy), host=config.host, endpoints=policy.endpoints,
        budget_model=config.budget_model, budget_per_min=budget, request_timeout_ms=request_ms,
        connect_timeout_ms=connect_ms, max_body_bytes=body, max_lifetime_s=lifetime)


def open_real_session() -> NoReturn:
    """The only construction entry point, and it always refuses. It takes nothing, reads nothing and has no enabled
    branch: there is no switch to flip in this build."""
    raise RealNetworkRefused()


class RequestEvent(StrEnum):
    """Only what a runtime can OBSERVE. None of these says whether bytes left the machine; no name claims it."""
    VALID_RESPONSE = "VALID_RESPONSE"
    HTTP_ERROR_RESPONSE = "HTTP_ERROR_RESPONSE"
    RESTRICTION_RESPONSE = "RESTRICTION_RESPONSE"  # HTTP 429, 418 or 451
    INVALID_RESPONSE = "INVALID_RESPONSE"
    OVERSIZED_RESPONSE = "OVERSIZED_RESPONSE"
    UNCERTAIN_TRANSPORT_FAILURE = "UNCERTAIN_TRANSPORT_FAILURE"
    UNCERTAIN_CANCELLATION = "UNCERTAIN_CANCELLATION"
    GATE_REFUSED_BEFORE_SEND = "GATE_REFUSED_BEFORE_SEND"
    UNKNOWN_AUTHORIZATION_COMMIT = "UNKNOWN_AUTHORIZATION_COMMIT"


# None means: terminal. The session cannot vouch for what the database holds, so no cleanup may assume ownership and the
# runtime must handle it explicitly instead of skipping it.
_OUTCOME: dict[RequestEvent, GateOutcome | None] = {
    RequestEvent.VALID_RESPONSE: GateOutcome.SUCCESS,
    RequestEvent.HTTP_ERROR_RESPONSE: GateOutcome.FAILED,
    RequestEvent.RESTRICTION_RESPONSE: GateOutcome.FAILED,
    RequestEvent.INVALID_RESPONSE: GateOutcome.FAILED,
    RequestEvent.OVERSIZED_RESPONSE: GateOutcome.FAILED,
    RequestEvent.UNCERTAIN_TRANSPORT_FAILURE: GateOutcome.UNKNOWN,
    RequestEvent.UNCERTAIN_CANCELLATION: GateOutcome.UNKNOWN,
    RequestEvent.GATE_REFUSED_BEFORE_SEND: GateOutcome.FAILED,
    RequestEvent.UNKNOWN_AUTHORIZATION_COMMIT: None,
}


def outcome_for(event: RequestEvent) -> GateOutcome | None:
    """The gate outcome a finished request earns. An event that is not a RequestEvent is refused, never guessed."""
    if not isinstance(event, RequestEvent):
        raise ContractError("an observed RequestEvent is required")
    return _OUTCOME[event]
