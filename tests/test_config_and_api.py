import pytest
from fastapi.testclient import TestClient

from tradeplat.api.main import create_app
from tradeplat.core.config import Settings
from tradeplat.core.logging import redact


def test_test_env_refuses_live_keys():
    with pytest.raises(ValueError):
        Settings(app_env="test", binance_live_api_key="abc")


def test_live_mode_requires_flag():
    with pytest.raises(ValueError):
        Settings(app_env="test", trading_mode="LIVE")


def test_default_mode_is_paper_and_live_disabled():
    s = Settings(_env_file=None)
    assert s.trading_mode == "PAPER" and not s.live_trading_enabled


def test_redaction():
    out = redact("GET /fapi/v1/order?symbol=BTCUSDT&signature=deadbeef X-MBX-APIKEY: k123 Bearer tok")
    assert "deadbeef" not in out and "k123" not in out and "tok" not in out


@pytest.fixture
def client(tmp_path):
    s = Settings(_env_file=None, app_env="test", database_url=f"sqlite:///{tmp_path / 't.db'}",
                 operator_token="op-secret")
    with TestClient(create_app(s)) as c:
        yield c


def test_health(client):
    r = client.get("/health").json()
    assert r["status"] == "ok" and r["db"] and r["mode"] == "PAPER"
    assert r["kill_switch"] is False and r["live_trading_enabled"] is False


def test_kill_switch_flow(client):
    assert client.post("/kill-switch/engage", json={"reason": "manual test"}).status_code == 200
    assert client.get("/health").json()["kill_switch"] is True
    assert client.post("/kill-switch/release", json={"reason": "done"}).status_code == 401
    r = client.post("/kill-switch/release", json={"reason": "done"}, headers={"Authorization": "Bearer wrong"})
    assert r.status_code == 401
    r = client.post("/kill-switch/release", json={"reason": "done"}, headers={"Authorization": "Bearer op-secret"})
    assert r.status_code == 200 and client.get("/health").json()["kill_switch"] is False
    actions = [a["action"] for a in client.get("/audit", headers={"Authorization": "Bearer op-secret"}).json()]
    assert actions == ["kill_switch_release", "kill_switch_engage"]


def test_risk_config_read_only(client):
    assert client.get("/risk/config").json()["live_trading_enabled"] is False
    assert client.put("/risk/config", json={}).status_code == 405
