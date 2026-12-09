"""Proof that the provider code can only read public market data, and that tests cannot reach the internet."""
import importlib.util
import inspect
import re
import socket
from pathlib import Path

import pytest

from tradeplat.market_data.providers import base
from tradeplat.market_data.providers.binance import adapter as binance_adapter
from tradeplat.market_data.providers.binance import endpoints
from tradeplat.market_data.providers.http import Transport

ROOT = Path(__file__).resolve().parents[1]
PROVIDERS = ROOT / "tradeplat" / "market_data" / "providers"
SOURCES = sorted(PROVIDERS.rglob("*.py"))

# Anything that would let this code hold a credential, sign a request, use a non-GET method or reach a private,
# margin, futures or trading endpoint. Matched case-insensitively against the source text.
FORBIDDEN_EVERYWHERE = [
    ".post(", ".put(", ".patch(", ".delete(", ".request(", "method=", "verify=false", "follow_redirects=true",
    "trust_env=true", "/api/v3/order", "/api/v3/account", "/api/v3/mytrades", "/sapi", "/fapi", "/dapi", "/eapi",
    "wss://", "websocket", "x-mbx-apikey", "ws-api",
]
# The transport legitimately NAMES the forbidden parameters (to refuse them), so credential words are checked
# in every other module.
FORBIDDEN_OUTSIDE_TRANSPORT = ["signature", "apikey", "api_key", "authorization", "secret", "password", "bearer",
                               "token", "hmac", "recvwindow", "timestamp", "listenkey"]


def test_the_scan_really_covers_the_provider_package():
    assert len(SOURCES) >= 7 and any(p.name == "http.py" for p in SOURCES)


@pytest.mark.parametrize("path", SOURCES, ids=lambda p: p.name)
def test_no_source_file_mentions_private_trading_or_unsafe_http_features(path):
    text = path.read_text().lower()
    assert [w for w in FORBIDDEN_EVERYWHERE if w in text] == []
    if path.name != "http.py":
        assert [w for w in FORBIDDEN_OUTSIDE_TRANSPORT if w in text] == []


@pytest.mark.parametrize("path", SOURCES, ids=lambda p: p.name)
def test_the_provider_package_depends_only_on_core_and_market_data_models(path):
    imports = re.findall(r"^\s*(?:from|import)\s+(tradeplat[\w.]*)", path.read_text(), flags=re.M)
    allowed = ("tradeplat.core.", "tradeplat.market_data.")
    assert [i for i in imports if not i.startswith(allowed)] == []  # no database, no trading, no risk, no AI


def test_exactly_four_public_get_endpoints_exist():
    assert set(endpoints.ENDPOINTS) == {"/api/v3/time", "/api/v3/exchangeInfo", "/api/v3/klines",
                                        "/api/v3/ticker/24hr"}
    assert endpoints.ALLOWED_HOSTS == {"data-api.binance.vision", "api.binance.com"}
    assert endpoints.DEFAULT_BASE_URL == "https://data-api.binance.vision"


def test_the_transport_exposes_one_read_method_and_no_way_to_choose_a_method_or_add_headers():
    public = {n for n, _ in inspect.getmembers(Transport, inspect.isfunction) if not n.startswith("_")}
    assert public == {"get_json", "close"}
    assert list(inspect.signature(Transport.get_json).parameters) == ["self", "path", "params"]


@pytest.mark.parametrize("cls", [Transport, binance_adapter.BinanceSpotAdapter, base.MarketDataProvider])
def test_no_public_name_suggests_order_placement_or_account_access(cls):
    names = [n for n in dir(cls) if not n.startswith("_")]
    suspicious = r"order|trade|buy|sell|withdraw|cancel|account|balance|sign|auth"
    assert [n for n in names if re.search(suspicious, n, re.I)] == []


def test_there_is_no_failover_machinery():
    text = "".join(p.read_text().lower() for p in SOURCES)
    assert "failover" not in text.replace("no automatic failover", "").replace("no failover", "")
    assert len(endpoints.ALLOWED_HOSTS) == 2  # two hosts may be chosen by the caller; nothing switches by itself


# --- the manual probe ---

def load_probe():
    spec = importlib.util.spec_from_file_location("binance_probe", ROOT / "scripts" / "binance_probe.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_retired_probe_returns_before_building_anything_with_or_without_the_flag(capsys):
    probe = load_probe()
    assert probe.main([]) == 2 and probe.main(["--run"]) == 2
    assert "retired" in capsys.readouterr().err
    assert not hasattr(probe, "make_transport") and not hasattr(probe, "BinanceSpotAdapter")


def test_the_retired_probe_contains_no_network_capable_code():
    text = (ROOT / "scripts" / "binance_probe.py").read_text()
    imported = set(re.findall(r"^\s*(?:import|from)\s+([\w.]+)", text, flags=re.M))
    assert imported == {"sys"}  # nothing from tradeplat, httpx or the standard network modules
    assert not [w for w in FORBIDDEN_EVERYWHERE + FORBIDDEN_OUTSIDE_TRANSPORT if w in text.lower()]
    assert "get_json" not in text and "Transport(" not in text


# --- the test suite's own network guard ---

def test_external_name_lookups_and_connections_are_blocked_in_tests():
    with pytest.raises(RuntimeError, match="must not use the network"):
        socket.getaddrinfo("data-api.binance.vision", 443)
    with pytest.raises(RuntimeError, match="must not use the network"):
        socket.create_connection(("93.184.216.34", 80), timeout=1)


def test_loopback_still_works_for_the_local_test_database():
    with socket.socket() as server:
        server.bind(("127.0.0.1", 0))
        server.listen(1)
        with socket.create_connection(server.getsockname(), timeout=2):
            pass
