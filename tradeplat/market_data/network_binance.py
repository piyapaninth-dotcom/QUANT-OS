"""The one real-network configuration: Binance public Spot market data (D-038). No credentials, no orders.

Building a session sends nothing. Every request is allowed only if the database holds this deployment's identity, this
exact policy and an unrevoked, unexpired authorization (the capability gate checks this).
"""
from typing import TYPE_CHECKING

from tradeplat.market_data.network_capabilities import SCHEMA_VERSION, Capability, CapabilityPolicy, DeploymentIdentity
from tradeplat.market_data.network_factory import BudgetModel, FactoryConfig
from tradeplat.market_data.network_session import NetworkSession, _open_sealed_session
from tradeplat.market_data.providers.binance import endpoints
from tradeplat.market_data.providers.http import HttpPolicy

if TYPE_CHECKING:
    from sqlalchemy import Engine

HOST = "data-api.binance.vision"  # Binance's market-data-only host
HTTP = HttpPolicy()  # the conservative defaults: 1,200 of Binance's 6,000 weight per minute
# Changing any value changes the policy hash, so an existing authorization stops matching: activate again.
POLICY = CapabilityPolicy(
    schema_version=SCHEMA_VERSION, capability=Capability.BINANCE_REST_PUBLIC, provider="binance", protocol="https",
    hosts=(HOST,), endpoints=tuple(sorted(endpoints.ENDPOINTS)), budget_per_min=HTTP.weight_budget_per_min,
    request_timeout_ms=int(HTTP.read_timeout_s * 1000), connect_timeout_ms=int(HTTP.connect_timeout_s * 1000),
    max_body_bytes=HTTP.max_body_bytes, max_lifetime_s=86_400)


def open_binance_session(engine: Engine, deployment: DeploymentIdentity) -> NetworkSession:
    config = FactoryConfig(capability=POLICY.capability, policy=POLICY, expected_deployment=deployment, host=HOST,
                           budget_model=BudgetModel.WEIGHTED_REQUEST)
    return _open_sealed_session(config, engine, http_policy=HTTP, endpoints=endpoints.ENDPOINTS,
                                code_hosts=endpoints.ALLOWED_HOSTS, code_endpoints=tuple(endpoints.ENDPOINTS))
