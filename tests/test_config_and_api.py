import pytest
from fastapi.testclient import TestClient

from tradeplat.api.main import create_app
from tradeplat.core.config import Settings, TradingMode
from tradeplat.core.logging import redact


@pytest.mark.parametrize("mode", ["LIVE", "TESTNET", "SHADOW"])
def test_live_and_testnet_modes_do_not_exist(mode):
    assert mode not in {m.value for m in TradingMode}
    with pytest.raises(ValueError):
        Settings(_env_file=None, trading_mode=mode)


def test_default_mode_is_paper():
    assert Settings(_env_file=None).trading_mode == "PAPER"


def test_no_exchange_credential_or_live_switch_settings():
    forbidden = ("binance", "exchange", "live", "testnet", "secret")
    fields = [f for f in Settings.model_fields if any(w in f for w in forbidden)]
    assert fields == []


def test_exchange_keys_in_env_file_are_never_loaded(tmp_path):
    env = tmp_path / ".env"
    env.write_text("BINANCE_LIVE_API_KEY=abc\nBINANCE_TESTNET_API_SECRET=def\nLIVE_TRADING_ENABLED=true\n")
    dumped = str(Settings(_env_file=env).model_dump())
    assert "abc" not in dumped and "def" not in dumped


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


PROTECTED = [("get", "/audit", None), ("post", "/kill-switch/release", {"reason": "try it"})]


def make_client(tmp_path, **settings):
    s = Settings(app_env="test", database_url=f"sqlite:///{tmp_path / 'a.db'}", **settings)
    return TestClient(create_app(s))


@pytest.mark.parametrize("token", ["", "   "])
@pytest.mark.parametrize("method,path,body", PROTECTED)
def test_blank_operator_token_locks_protected_endpoints(tmp_path, token, method, path, body):
    with make_client(tmp_path, _env_file=None, operator_token=token) as c:
        for headers in ({}, {"Authorization": ""}, {"Authorization": "Bearer "}, {"Authorization": f"Bearer {token}"}):
            assert c.request(method, path, json=body, headers=headers).status_code == 503


@pytest.mark.parametrize("method,path,body", PROTECTED)
def test_blank_operator_token_from_env_file_locks_endpoints(tmp_path, method, path, body):
    # The real-world case: .env.example copied as-is, with an inline comment after the empty value.
    env = tmp_path / ".env"
    env.write_text("OPERATOR_TOKEN=                  # long random string\n")
    with make_client(tmp_path, _env_file=env) as c:
        assert c.request(method, path, json=body).status_code == 503


@pytest.mark.parametrize("method,path,body", PROTECTED)
def test_missing_or_wrong_credentials_rejected(client, method, path, body):
    bad = [{}, {"Authorization": ""}, {"Authorization": "Bearer "}, {"Authorization": "Bearer wrong"},
           {"Authorization": "op-secret"}, {"Authorization": "Basic op-secret"}]
    for headers in bad:
        assert client.request(method, path, json=body, headers=headers).status_code == 401, headers
    assert client.get("/health").json()["kill_switch"] is False  # nothing changed


def test_risk_config_read_only(client):
    assert "live_trading_enabled" not in client.get("/risk/config").json()  # no live switch exists
    assert client.put("/risk/config", json={}).status_code == 405
