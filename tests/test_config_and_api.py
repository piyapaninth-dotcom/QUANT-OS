import json

import pytest
from fastapi.testclient import TestClient

from tests.conftest import migrate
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
def client(db_url):
    s = Settings(_env_file=None, app_env="test", database_url=db_url, operator_token="op-secret")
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
    s = Settings(app_env="test", database_url=migrate(f"sqlite:///{tmp_path / 'a.db'}"), **settings)
    return TestClient(create_app(s))


@pytest.mark.parametrize("token", ["", "   "])
@pytest.mark.parametrize("method,path,body", PROTECTED)
def test_blank_operator_token_locks_protected_endpoints(tmp_path, token, method, path, body):
    with make_client(tmp_path, _env_file=None, operator_token=token) as c:
        c.post("/kill-switch/engage", json={"reason": "engage first"})
        for headers in ({}, {"Authorization": ""}, {"Authorization": "Bearer "}, {"Authorization": f"Bearer {token}"}):
            assert c.request(method, path, json=body, headers=headers).status_code == 503
        assert c.get("/health").json()["kill_switch"] is True  # still engaged


@pytest.mark.parametrize("method,path,body", PROTECTED)
def test_blank_operator_token_from_env_file_locks_endpoints(tmp_path, method, path, body):
    # The real-world case: .env.example copied as-is, with an inline comment after the empty value.
    env = tmp_path / ".env"
    env.write_text("OPERATOR_TOKEN=                  # long random string\n")
    with make_client(tmp_path, _env_file=env) as c:
        assert c.request(method, path, json=body).status_code == 503


@pytest.mark.parametrize("method,path,body", PROTECTED)
def test_missing_or_wrong_credentials_rejected(client, monkeypatch, method, path, body):
    monkeypatch.setattr("tradeplat.api.main.MAX_WRONG_TOKENS", 100)  # this test is about which forms are refused
    client.post("/kill-switch/engage", json={"reason": "engage first"})
    bad = [
        {}, {"Authorization": ""}, {"Authorization": "Bearer"}, {"Authorization": "Bearer "},
        {"Authorization": "Bearer   "}, {"Authorization": "Bearer wrong"}, {"Authorization": "bearer wrong"},
        {"Authorization": "Bearer op-secretX"}, {"Authorization": "Bearer op-secre"},
        {"Authorization": "Bearer op-secret extra"}, {"Authorization": "Bearerop-secret"},
        {"Authorization": "op-secret"}, {"Authorization": "Basic op-secret"}, {"Authorization": "Token op-secret"},
        {"X-Operator-Token": "op-secret"}, {"Cookie": "token=op-secret"},
    ]
    for headers in bad:
        assert client.request(method, path, json=body, headers=headers).status_code == 401, headers
    assert client.get("/health").json()["kill_switch"] is True  # still engaged: no bad credential released it
    actions = [a["action"] for a in client.get("/audit", headers={"Authorization": "Bearer op-secret"}).json()]
    assert "kill_switch_release" not in actions


def test_wrong_tokens_are_limited_but_the_stop_still_works(client, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr("tradeplat.api.main.time.monotonic", lambda: clock[0])
    right, wrong = {"Authorization": "Bearer op-secret"}, {"Authorization": "Bearer nope"}
    assert [client.get("/audit").status_code for _ in range(20)] == [401] * 20  # no token offered: not a guess
    assert [client.get("/audit", headers=wrong).status_code for _ in range(10)] == [401] * 10
    refused = client.get("/audit", headers=right)  # the right one too, or guessing would simply continue
    assert refused.status_code == 429 and refused.headers["retry-after"] == "60"
    assert client.post("/kill-switch/engage", json={"reason": "stop"}, headers=wrong).status_code == 200
    clock[0] += 59.5
    assert [client.get("/audit", headers=wrong).status_code for _ in range(20)] == [429] * 20
    assert client.get("/audit", headers=right).headers["retry-after"] == "1"
    clock[0] += 0.5  # guesses made while paused did not make the pause longer
    assert client.get("/audit", headers=right).status_code == 200


def test_bearer_scheme_is_case_insensitive(client):
    # RFC 7235: auth schemes are case-insensitive. The token itself must still match exactly.
    client.post("/kill-switch/engage", json={"reason": "engage first"})
    r = client.post("/kill-switch/release", json={"reason": "resume"}, headers={"Authorization": "bearer op-secret"})
    assert r.status_code == 200 and client.get("/health").json()["kill_switch"] is False


@pytest.mark.parametrize("token", [None, "", "   "])
def test_engage_works_without_any_operator_token(tmp_path, token):
    # Fail-safe: stopping trading must work even when the operator token is missing or misconfigured,
    # and an empty "Bearer " must never count as authenticated.
    with make_client(tmp_path, _env_file=None, operator_token=token) as c:
        for headers in ({}, {"Authorization": "Bearer "}, {"Authorization": "Bearer wrong"}):
            assert c.post("/kill-switch/engage", json={"reason": "stop now"}, headers=headers).status_code == 200
        assert c.get("/health").json()["kill_switch"] is True


def test_audit_actor_is_server_controlled(client):
    op = {"Authorization": "Bearer op-secret"}
    client.post("/kill-switch/engage", json={"reason": "anon stop", "actor": "admin"})
    client.post("/kill-switch/engage", json={"reason": "bad token", "actor": "admin"},
                headers={"Authorization": "Bearer wrong"})  # wrong token must still engage
    client.post("/kill-switch/engage", json={"reason": "op stop"}, headers=op)
    client.post("/kill-switch/release", json={"reason": "resume", "actor": "someone-else"}, headers=op)
    log = client.get("/audit", headers=op).json()
    assert [(a["action"], a["actor"]) for a in log] == [
        ("kill_switch_release", "local-operator"),
        ("kill_switch_engage", "local-operator"),
        ("kill_switch_engage", "unauthenticated"),
        ("kill_switch_engage", "unauthenticated"),
    ]
    assert "admin" not in str(log) and "someone-else" not in str(log)  # claimed names are never stored
    assert all(a["detail"]["source_ip"] for a in log if a["action"] == "kill_switch_engage")


SPOOF_HEADERS = {"X-Forwarded-For": "6.6.6.6", "X-Real-IP": "7.7.7.7", "Forwarded": "for=8.8.8.8",
                 "X-Actor": "admin", "X-User": "admin", "X-Remote-User": "admin", "X-Operator": "admin"}


def test_audit_actor_and_source_cannot_be_spoofed_by_headers(client):
    op = {"Authorization": "Bearer op-secret"}
    client.post("/kill-switch/engage", json={"reason": "anon", "actor": "admin"}, headers=SPOOF_HEADERS)
    r = client.post("/kill-switch/engage", json={"reason": "operator stop"}, headers={**SPOOF_HEADERS, **op})
    assert r.status_code == 200
    log = client.get("/audit", headers=op).json()
    assert [a["actor"] for a in log] == ["local-operator", "unauthenticated"]
    text = str(log)
    assert "admin" not in text and not any(ip in text for ip in ("6.6.6.6", "7.7.7.7", "8.8.8.8"))


def test_server_launch_commands_ignore_proxy_headers():
    # Uvicorn trusts X-Forwarded-For from 127.0.0.1 by default, which lets a local caller fake the audited
    # source_ip (verified 2026-12-07). There is no proxy in front of the API, so every launch command must
    # disable proxy headers.
    from tradeplat.core.config import ROOT
    dockerfile = (ROOT / "Dockerfile").read_text()
    assert '"--no-proxy-headers"' in dockerfile.split("CMD", 1)[1]
    for doc in ("README.md", "docs/DATABASE.md"):
        launches = [ln for ln in (ROOT / doc).read_text(encoding="utf-8").splitlines() if "uvicorn tradeplat" in ln]
        assert launches and all("--no-proxy-headers" in ln for ln in launches), doc


def test_risk_config_read_only(client):
    assert "live_trading_enabled" not in client.get("/risk/config").json()  # no live switch exists
    assert client.put("/risk/config", json={}).status_code == 405


@pytest.mark.parametrize("chunked", [False, True])
def test_an_oversized_body_is_refused_and_changes_nothing(client, chunked):
    big = b'{"reason": "' + b"x" * 20_000 + b'"}'
    content = iter([big[:9_000], big[9_000:]]) if chunked else big  # chunked: no Content-Length to trust
    r = client.post("/kill-switch/engage", content=content, headers={"Content-Type": "application/json"})
    assert r.status_code == 413 and len(r.content) < 100
    assert r.headers["X-Frame-Options"] == "DENY"
    assert client.get("/health").json()["kill_switch"] is False


def test_the_longest_allowed_reason_still_engages(client):
    body = json.dumps({"reason": "\U0001F6D1" * 500})  # each sent as 12 bytes of escapes: the worst case
    r = client.post("/kill-switch/engage", content=body, headers={"Content-Type": "application/json"})
    assert r.status_code == 200
