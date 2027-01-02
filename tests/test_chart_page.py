"""The price chart page: served by the app, and it loads nothing from outside."""
import re
import socket

from fastapi.testclient import TestClient
from sqlalchemy import create_engine

from tests.conftest import migrate
from tests.test_candle_api import add
from tradeplat.api.main import STATIC, create_app
from tradeplat.core.config import Settings


def test_the_page_and_its_library_are_served_from_this_app():
    client = TestClient(create_app())
    page = client.get("/")
    assert page.status_code == 200 and "/api/v1/candles" in page.text
    assert page.headers["cache-control"] == "no-cache"
    loaded = re.findall(r'(?:src|href)="([^"]+)"', page.text)
    # all from this app
    assert loaded == ["/overview", "/markets", "/portfolio", "/risk", "/research", "/lab", "/settings",
                      "/static/lightweight-charts.standalone.production.js", "/static/stop.js"]
    assert all(client.get(u).status_code == 200 for u in loaded[-2:])
    assert "http://" not in page.text and "https://" not in page.text
    assert "innerHTML" not in page.text
    assert (STATIC / "lightweight-charts.LICENSE").exists()


def test_the_page_shows_the_summary_from_stored_candles(tmp_path):
    url = migrate(f"sqlite:///{tmp_path / 'p.db'}")
    settings = Settings(_env_file=None, app_env="test", database_url=url)
    with TestClient(create_app(settings)) as client:
        assert "/api/v1/ai/report" in client.get("/").text
        ask = {"symbol": "BTCUSDT", "timeframe": "1h"}
        empty = client.get("/api/v1/ai/report", params=ask)
        assert empty.status_code == 409 and empty.json()["error"] == "NO_REPORT"
        add(create_engine(url), range(3))
        out = client.get("/api/v1/ai/report", params=ask).json()
        assert out["verified_facts"][0] == "Last close 105." and out["data_until"].endswith("Z")
        assert client.get("/api/v1/ai/report", params={"symbol": "x", "timeframe": "1h"}).status_code == 400
        assert client.post("/api/v1/ai/report", params=ask).status_code == 405


def test_the_report_route_cannot_reach_a_real_provider(tmp_path, monkeypatch):
    url = migrate(f"sqlite:///{tmp_path / 'r.db'}")
    add(create_engine(url), range(3))
    connect = socket.socket.connect

    def local_only(sock, address):  # asyncio itself connects to this computer on Windows
        assert address[0] in ("127.0.0.1", "::1"), f"network used: {address}"
        return connect(sock, address)

    monkeypatch.setattr(socket.socket, "connect", local_only)
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: (_ for _ in ()).throw(AssertionError("DNS used")))
    ask = {"symbol": "BTCUSDT", "timeframe": "1h"}
    for name, status in (("fake", 200), ("anthropic", 409)):
        settings = Settings(_env_file=None, app_env="test", database_url=url, ai_provider=name,
                            anthropic_api_key="sk-secret-value")
        with TestClient(create_app(settings)) as client:
            reply = client.get("/api/v1/ai/report", params=ask)
        assert reply.status_code == status and "sk-secret-value" not in reply.text
    assert reply.json() == {"error": "NO_REPORT", "detail": "no report could be made"}
