"""The Binance real-network configuration (D-038). Offline: a fake PostgreSQL engine; nothing is ever requested."""
import httpx
import pytest
from sqlalchemy import create_engine

from tests.test_network_factory import ID
from tests.test_network_policy_repository import fake_pg_engine
from tradeplat.core.config import ROOT
from tradeplat.market_data.network_binance import HOST, POLICY, open_binance_session
from tradeplat.market_data.network_capabilities import activation_readiness, validate_policy
from tradeplat.market_data.providers.base import ProviderGateUnavailable


def test_the_policy_is_complete_and_public_data_only():
    assert validate_policy(POLICY) is POLICY and not activation_readiness(POLICY)
    assert POLICY.hosts == (HOST,) and all(p.startswith("/api/v3/") for p in POLICY.endpoints)
    assert not [p for p in POLICY.endpoints if "order" in p or "account" in p]


def test_the_session_holds_a_real_client_bound_to_the_gate_and_building_sends_nothing():
    session = open_binance_session(fake_pg_engine(), ID)
    client = session._transport
    assert isinstance(client._client._transport, httpx.HTTPTransport)
    assert client._gate is session._gate and client.base_url == f"https://{HOST}"
    session.close()


def test_without_postgresql_there_is_no_session(tmp_path):
    with pytest.raises(ProviderGateUnavailable):
        open_binance_session(create_engine(f"sqlite:///{tmp_path / 'x.db'}"), ID)


def test_only_the_download_runner_opens_it():
    users = [p.name for p in (ROOT / "tradeplat").rglob("*.py")
             if "open_binance_session" in p.read_text(encoding="utf-8")]
    assert sorted(users) == ["download.py", "live.py", "network_binance.py"]
