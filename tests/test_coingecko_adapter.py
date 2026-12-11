"""M2-C6b-3: the offline metadata adapter. Hosts, paths, parameter names and payloads are all SYNTHETIC and every reply
is scripted through httpx.MockTransport; nothing here uses the network."""
import ast
import logging
from datetime import datetime
from decimal import Decimal

import httpx
import pytest

from tests.binance_helpers import FakeTime, Server, status
from tests.test_coingecko_foundation import BTC, ETH, FIXTURE, NOW, PACKAGE, reply, row
from tradeplat.market_data.providers.base import (
    GeoRestricted,
    MalformedResponse,
    ProviderBanned,
    ProviderError,
    ProviderGateUnavailable,
    ProviderUnavailable,
    RateLimited,
    UnsupportedSymbol,
)
from tradeplat.market_data.providers.coingecko.adapter import CoinGeckoMetadataAdapter
from tradeplat.market_data.providers.coingecko.parsing import MetadataCode, MetadataError
from tradeplat.market_data.providers.coingecko.transport import (
    PROVISIONAL_POLICY,
    make_offline_transport,
    raw_body,
)
from tradeplat.market_data.providers.http import HttpPolicy

HOST, PATH = "https://metadata.test", "/synthetic/markets"
BOTH = reply(row(BTC), row(ETH))


def body(content, code=200, headers=None):
    return httpx.Response(code, content=content, headers=headers)


def setup(*replies, **kw):
    server, fake = Server(replies), FakeTime()
    transport = make_offline_transport(HOST, path=PATH, http_transport=httpx.MockTransport(server), clock=fake.clock,
                                       sleep=fake.sleep, rng=lambda: 0.5, **kw)
    return CoinGeckoMetadataAdapter(transport, path=PATH), server, fake


def fetch(adapter, assets=("BTC", "ETH")):
    return adapter.asset_metadata(list(assets), observed_at=NOW)


# --- request ---

def test_one_bounded_request_with_only_the_reviewed_ids_and_harmless_headers():
    adapter, server, _ = setup(body(BOTH))
    fetch(adapter, ("ETH", "BTC"))
    request = server.requests[0]
    assert len(server.requests) == 1 and request.method == "GET" and request.content == b""
    assert request.url.scheme == "https" and request.url.host == "metadata.test" and request.url.path == PATH
    assert dict(request.url.params) == {"synthetic_ids": "ethereum,bitcoin", "synthetic_currency": "usd"}
    assert set(request.headers) == {"host", "accept", "user-agent", "accept-encoding", "connection"}


@pytest.mark.parametrize(("assets", "code"), [
    ([], MetadataCode.BAD_REQUEST), ("BTC", MetadataCode.BAD_REQUEST), (b"BTC", MetadataCode.BAD_REQUEST),
    ({"BTC"}, MetadataCode.BAD_REQUEST), (None, MetadataCode.BAD_REQUEST), (["BTC"] * 21, MetadataCode.BAD_REQUEST),
    (["BTC", "BTC"], MetadataCode.BAD_REQUEST), (["DOGE"], MetadataCode.UNMAPPED_ASSET),
    (["BTC", "btc"], None), (["bitcoin"], None), ([1], None),
], ids=repr)
def test_an_invalid_batch_sends_nothing(assets, code):
    adapter, server, _ = setup()
    with pytest.raises(MetadataError) as raised:
        adapter.asset_metadata(assets, observed_at=NOW)
    assert server.requests == [] and (code is None or raised.value.code is code)


@pytest.mark.parametrize("when", [None, "2026-12-01T10:00:00Z", datetime(2026, 12, 1)], ids=repr)
def test_a_missing_or_naive_observation_time_sends_nothing(when):
    adapter, server, _ = setup()
    with pytest.raises(MetadataError):
        adapter.asset_metadata(["BTC"], observed_at=when)
    assert server.requests == []


def test_the_adapter_offers_metadata_and_nothing_else():
    public = [n for n in dir(CoinGeckoMetadataAdapter) if not n.startswith("_")]
    assert public == ["asset_metadata", "asset_metadata_with_warnings"]


# --- results ---

def test_the_synthetic_fixture_round_trips_in_the_requested_order():
    adapter, _, _ = setup(body(FIXTURE.read_bytes()))
    items = fetch(adapter, ("ETH", "BTC"))
    assert [i.asset for i in items] == ["ETH", "BTC"]
    assert all(i.source == "coingecko:synthetic-offline" and i.observed_at == NOW for i in items)


@pytest.mark.parametrize("asset", ["BTC", "ETH"])
def test_one_asset(asset):
    adapter, _, _ = setup(body(reply(row(BTC if asset == "BTC" else ETH))))
    assert [i.asset for i in fetch(adapter, (asset,))] == [asset]


def test_numbers_stay_exact_and_nullable_fields_stay_none():
    huge = "123456789012345678901234567"
    adapter, _, _ = setup(body(reply(row(BTC, market_cap=huge, circulating_supply="1.000000000000000001",
                                         max_supply="null", total_supply="2.1e7", market_cap_rank="null"))))
    (item,) = fetch(adapter, ("BTC",))
    assert item.market_cap_usd == Decimal(huge) and item.circulating_supply == Decimal("1.000000000000000001")
    assert item.total_supply == Decimal("2.1e7") and item.max_supply is None and item.market_cap_rank is None


def test_supply_warnings_are_logged_and_the_values_are_not_repaired(caplog):
    adapter, _, _ = setup(body(reply(row(BTC, max_supply="1"))))
    with caplog.at_level(logging.WARNING):
        (item,) = fetch(adapter, ("BTC",))
    assert item.max_supply == Decimal(1) and "MAX_SUPPLY_BELOW_CIRCULATING" in caplog.text


@pytest.mark.parametrize(("content", "code"), [
    (reply(row(BTC, id='"dogecoin"')), MetadataCode.UNEXPECTED_ID),
    (reply(row(BTC, symbol='"xbt"')), MetadataCode.SYMBOL_MISMATCH),
    ("[]", MetadataCode.MISSING_ASSET), (reply(row(BTC), row(BTC)), MetadataCode.DUPLICATE_ID),
    (reply(row(BTC, max_supply=None)), MetadataCode.MISSING_FIELD),
    (reply(row(BTC, last_updated='"2026-12-01T10:00:00"')), MetadataCode.BAD_TIME),
    (reply(row(BTC, last_updated='"2026-12-01T11:00:00Z"')), MetadataCode.FUTURE_TIME),
    (reply(row(BTC, market_cap="NaN")), MetadataCode.NON_FINITE_NUMBER),
    (reply(row(BTC, market_cap="Infinity")), MetadataCode.NON_FINITE_NUMBER),
    ('[{"id": "bitcoin", "id": "bitcoin"}]', MetadataCode.DUPLICATE_KEY),
    (b"\xff", MetadataCode.MALFORMED_JSON), (b"", MetadataCode.MALFORMED_JSON), ("{}", MetadataCode.BAD_SHAPE),
    ('{"code": -1121}', MetadataCode.BAD_SHAPE),
], ids=lambda v: v.name if isinstance(v, MetadataCode) else "body")
def test_a_bad_reply_is_a_typed_failure_after_one_request(content, code):
    adapter, server, fake = setup(body(content))
    with pytest.raises(MetadataError) as raised:
        fetch(adapter, ("BTC",))
    assert raised.value.code is code and len(server.requests) == 1 and fake.sleeps == []


def test_items_and_warnings_come_back_together_from_one_request():
    adapter, server, _ = setup(body(reply(row(BTC, max_supply="1"), row(ETH))))
    result = adapter.asset_metadata_with_warnings(["ETH", "BTC"], observed_at=NOW)
    assert [i.asset for i in result.items] == ["ETH", "BTC"] and len(server.requests) == 1
    assert ("BTC", "MAX_SUPPLY_BELOW_CIRCULATING") in [(w.asset, w.code.value) for w in result.warnings]
    assert {w.asset for w in result.warnings} == {"BTC"}


def test_a_clean_reply_has_no_warnings():
    adapter, _, _ = setup(body(reply(row(ETH))))
    assert adapter.asset_metadata_with_warnings(["ETH"], observed_at=NOW).warnings == ()


def test_the_warning_form_refuses_a_bad_batch_before_any_request():
    adapter, server, _ = setup()
    with pytest.raises(MetadataError):
        adapter.asset_metadata_with_warnings(["DOGE"], observed_at=NOW)
    assert server.requests == []


def test_known_limitation_the_shared_transport_applies_binance_error_codes():
    """Accepted for offline use only. Error classification must become provider-aware before any real access."""
    adapter, _, _ = setup(status(400, {"code": -1121}))
    with pytest.raises(UnsupportedSymbol):
        fetch(adapter)


# --- transport safety ---

@pytest.mark.parametrize("url", ["https://test", "https://invalid/", "https://a.invalid", "https://x.y-z.test"])
def test_reserved_hosts_are_accepted(url):
    make_offline_transport(url, path=PATH, http_transport=httpx.MockTransport(Server([])))


@pytest.mark.parametrize("url", [
    "https://api.coingecko.com", "https://coingecko.test.example.com", "https://example.invalid.evil.com",
    "https://localhost", "https://127.0.0.1", "https://[::1]", "https://nottest", "https://a.test.",
    "https://.test", "https://-a.test", "http://a.test", "https://u:p@a.test", "https://@a.test",
    "https://evil.com@a.test", "https://evil.com\\@a.test", "https://a.test:8443", "https://a.test/x",
    "https://a.test?q=1", "https://a.test#f", "https://A.TEST", "https://a.test\n", "https://a。test", "",
], ids=ascii)
def test_any_other_url_is_refused(url):
    with pytest.raises(ValueError, match="reserved"):
        make_offline_transport(url, path=PATH, http_transport=httpx.MockTransport(Server([])))


@pytest.mark.parametrize("path", ["/api/v3/coins/markets", "/synthetic", "/synthetic/", "/synthetic/../x",
                                  "synthetic/x", "/synthetic/x?a=1", "/synthetic/%2e%2e", ""])
def test_any_other_path_is_refused(path):
    with pytest.raises(ValueError, match="synthetic"):
        make_offline_transport(HOST, path=path, http_transport=httpx.MockTransport(Server([])))


def test_a_path_the_factory_did_not_allow_sends_nothing():
    _, server, _ = setup()
    transport = make_offline_transport(HOST, path=PATH, http_transport=httpx.MockTransport(server))
    with pytest.raises(ValueError, match="not an allowed"):
        fetch(CoinGeckoMetadataAdapter(transport, path="/synthetic/other"))
    assert server.requests == []


@pytest.mark.parametrize("real", [None, httpx.HTTPTransport()], ids=["none", "HTTPTransport"])
def test_only_a_mock_transport_is_accepted(real):
    with pytest.raises(ProviderGateUnavailable):
        make_offline_transport(HOST, path=PATH, http_transport=real)


def test_there_is_no_gate_argument():
    with pytest.raises(TypeError, match="gate"):
        make_offline_transport(HOST, path=PATH, http_transport=httpx.MockTransport(Server([])), gate=object())


def test_the_transport_is_locked_down():
    server = Server([])
    transport = make_offline_transport(HOST, path=PATH, http_transport=httpx.MockTransport(server))
    assert transport._gate is None and transport._body_decoder is raw_body
    assert transport._client.follow_redirects is False and transport._client.trust_env is False
    assert transport.policy is PROVISIONAL_POLICY and PROVISIONAL_POLICY.weight_budget_per_min == 5


@pytest.mark.parametrize(("code", "error", "requests"), [
    (302, ProviderError, 1), (400, ProviderError, 1), (429, RateLimited, 1), (418, ProviderBanned, 1),
    (451, GeoRestricted, 1), (503, ProviderUnavailable, 3),
])
def test_refusals_and_errors_are_raised_and_retries_are_bounded(code, error, requests):
    adapter, server, _ = setup(*[status(code, headers={"location": "https://example.com"})] * requests)
    with pytest.raises(error):
        fetch(adapter)
    assert len(server.requests) == requests


def test_a_ban_stops_the_next_call_before_it_is_sent():
    adapter, server, _ = setup(status(418))
    for _ in range(2):
        with pytest.raises(ProviderBanned):
            fetch(adapter)
    assert len(server.requests) == 1


def test_timeouts_are_retried_a_bounded_number_of_times():
    adapter, server, fake = setup(*[httpx.ReadTimeout("slow")] * 3)
    with pytest.raises(ProviderUnavailable):
        fetch(adapter)
    assert len(server.requests) == 3 and fake.sleeps == [0.5, 1.0]


def test_the_deadline_bounds_the_call():
    adapter, server, _ = setup(*[status(503)] * 3, policy=HttpPolicy(deadline_s=1.0))
    with pytest.raises(ProviderUnavailable, match="deadline"):
        fetch(adapter)
    assert len(server.requests) == 2


def test_the_provisional_budget_limits_repeated_calls():
    adapter, server, fake = setup(*[body(BOTH)] * 6)
    for _ in range(5):
        fetch(adapter)
    with pytest.raises((RateLimited, ProviderUnavailable)):
        fetch(adapter)
    assert len(server.requests) == 5 and fake.sleeps == []


@pytest.mark.parametrize("chunked", [False, True], ids=["declared", "streamed"])
def test_an_oversized_reply_never_reaches_the_parser(chunked):
    def big(_request):
        parts = [b" " * 600_000, b" " * 600_000]
        return httpx.Response(200, content=iter(parts) if chunked else b"".join(parts))

    adapter, server, _ = setup(big)
    with pytest.raises(MalformedResponse, match="larger than" if chunked else "declares"):
        fetch(adapter)
    assert len(server.requests) == 1


# --- source ---

@pytest.mark.parametrize("name", ["adapter.py", "transport.py"])
def test_the_new_modules_read_no_environment_clock_or_storage(name):
    text = (PACKAGE / name).read_text(encoding="utf-8")
    modules = {n.module for n in ast.walk(ast.parse(text)) if isinstance(n, ast.ImportFrom)}
    internal = [m for m in modules if m.startswith("tradeplat")]
    assert internal and all(m.startswith("tradeplat.market_data.providers.") for m in internal)
    for word in ("environ", "getenv", "json.loads", "Client(", "HTTPTransport", "RequestGate", "Thread",
                 "coingecko.com", "/api/v3"):
        assert word not in text, word
