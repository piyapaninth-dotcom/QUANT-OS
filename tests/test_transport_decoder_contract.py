"""M2-C6b-1: pins of the CURRENT transport behaviour, taken before a raw-body decoder hook is added.

These describe what the code does today, including behaviour that is lenient (see the "current behaviour" tests).
A later change that is meant to be invisible to Binance must keep every test here green without editing it. Every
reply is scripted through httpx.MockTransport; nothing uses the network.
"""
import inspect

import httpx
import pytest

from tests.binance_helpers import FakeTime, build, ok, status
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
from tradeplat.market_data.providers.binance import endpoints
from tradeplat.market_data.providers.binance.adapter import make_transport
from tradeplat.market_data.providers.http import FORBIDDEN_PARAMS, HttpPolicy, Transport, parse_json

TIME = endpoints.TIME
HOST = "https://data-api.binance.vision"


def body(content, code=200, headers=None):
    return httpx.Response(code, content=content, headers=headers)


def call(*replies, **kw):
    transport, server, fake = build(list(replies), **kw)
    return transport, server, fake, lambda: transport.get_json(TIME)


class Gate:
    """A permissive request gate that records what it was asked."""

    def __init__(self):
        self.checks = []
        self.records = []

    def check(self, path):
        self.checks.append(path)

    def record(self, kind, http_status, retry_after):
        self.records.append(http_status)

    def finish(self, outcome):
        pass


# --- constructor and public API ---

def parameters(function):
    return {n: (p.kind, p.default) for n, p in inspect.signature(function).parameters.items()}


def test_the_existing_transport_constructor_parameters_keep_their_kind_default_and_order():
    keyword = inspect.Parameter.KEYWORD_ONLY
    empty = inspect.Parameter.empty
    found = parameters(Transport.__init__)
    assert found["base_url"] == (inspect.Parameter.POSITIONAL_OR_KEYWORD, empty)
    required = {"allowed_hosts": (keyword, empty), "endpoints": (keyword, empty)}
    optional = {"policy": (keyword, None), "http_transport": (keyword, None), "gate": (keyword, None)}
    for name, expected in {**required, **optional}.items():
        assert found[name] == expected, name
    old = "self base_url allowed_hosts endpoints policy http_transport gate clock sleep rng".split()
    assert [n for n in found if n in old] == old
    for name, (kind, default) in found.items():
        if name not in old:  # anything added later must not disturb an existing caller
            assert kind is keyword and default is not empty, name


def test_the_binance_factory_signature_is_unchanged():
    signature = inspect.signature(make_transport)
    assert list(signature.parameters) == ["base_url", "policy", "http_transport", "gate", "clock", "sleep", "rng"]
    assert signature.parameters["base_url"].default == HOST
    assert all(p.kind is inspect.Parameter.KEYWORD_ONLY for n, p in signature.parameters.items() if n != "base_url")


def test_public_methods_and_the_get_json_signature():
    public = {n for n, _ in inspect.getmembers(Transport, inspect.isfunction) if not n.startswith("_")}
    assert public == {"get_json", "close"}
    assert list(inspect.signature(Transport.get_json).parameters) == ["self", "path", "params"]


def test_there_is_no_way_to_add_a_header_or_credential():
    names = set(inspect.signature(Transport.__init__).parameters) | set(inspect.signature(make_transport).parameters)
    assert not {n for n in names if any(w in n.lower() for w in ("header", "auth", "key", "secret", "credential"))}


# --- successful-response decoding ---

def test_objects_lists_scalars_and_integers_decode_as_is():
    for content, expected in ((b'{"a": "1.5", "b": [1, null, true]}', {"a": "1.5", "b": [1, None, True]}),
                              (b"[1, 2]", [1, 2]), (b"5", 5), (b'{"n": 12345678901234567890}',
                                                              {"n": 12345678901234567890})):
        *_, run = call(body(content))
        reply = run()
        assert reply.data == expected and reply.status == 200
        assert parse_json(content) == expected


def test_integers_stay_integers():
    *_, run = call(body(b'{"serverTime": 1796119200000}'))
    assert type(run().data["serverTime"]) is int


@pytest.mark.parametrize("content", [
    b'{"a": 1.5}', b'{"a": 1.0}', b'{"a": -0.0}', b'{"a": 1e5}', b'{"a": 1E+5}', b'{"a": [[2.5]]}', b'{"a": NaN}',
    b'{"a": Infinity}', b'{"a": -Infinity}', b"", b"   ", b"\xff", b'{"a": "\xff"}', b"{", b"[1,]", b"{} x",
    b"\xef\xbb\xbf{}", b"[" * 100_000,
], ids=lambda c: repr(c[:16]))
def test_refused_bodies_raise_malformed_response_after_exactly_one_request(content):
    _, server, fake, run = call(body(content))
    with pytest.raises(MalformedResponse) as raised:
        run()
    assert len(server.requests) == 1 and fake.sleeps == []  # a bad body is never retried
    assert raised.value.request_sent is not False  # it never claims that nothing was sent
    with pytest.raises((ValueError, RecursionError)):
        parse_json(content)


def test_current_behaviour_duplicate_json_keys_are_not_refused_and_the_last_one_wins():
    *_, run = call(body(b'{"a": 1, "a": 2}'))
    assert run().data == {"a": 2}


# --- error-response decoding (separate from the success path) ---

def error_of(content, code=400):
    _, server, fake, run = call(body(content, code))
    with pytest.raises(ProviderError) as raised:
        run()
    assert len(server.requests) == 1 and fake.sleeps == [] and raised.value.request_sent is True
    return raised.value


def test_the_binance_invalid_symbol_code_is_classified():
    assert type(error_of(b'{"code": -1121, "msg": "Invalid symbol."}')) is UnsupportedSymbol


def test_other_codes_are_a_generic_error_that_names_the_code_and_message():
    error = error_of(b'{"code": -1100, "msg": "Illegal characters"}')
    assert type(error) is ProviderError and "-1100" in str(error) and "Illegal characters" in str(error)


@pytest.mark.parametrize("content", [b"", b"<html>", b"[1]", b"null", b'{"code": -1121.0, "msg": "x"}',
                                     b'{"code": -1121, "msg": NaN}', b"\xff"])
def test_unusable_error_bodies_are_a_generic_error_without_a_code(content):
    error = error_of(content)
    assert type(error) is ProviderError and "exchange code None" in str(error)


def test_current_behaviour_one_decimal_number_anywhere_discards_the_whole_error_body():
    error = error_of(b'{"code": -1121, "msg": "Invalid symbol.", "extra": 1.5}')
    assert type(error) is ProviderError and "exchange code None" in str(error)  # NOT UnsupportedSymbol


def test_a_string_code_is_not_mistaken_for_the_integer_code():
    assert type(error_of(b'{"code": "-1121", "msg": "x"}')) is ProviderError


def test_error_messages_are_redacted_and_bounded():
    error = error_of(b'{"code": -2, "msg": "apikey=abcdef1234567890abcdef1234567890 ' + b"z" * 500 + b'"}')
    assert "abcdef1234567890" not in str(error) and len(str(error)) < 220


# --- safety invariants ---

@pytest.mark.parametrize("real", [None, httpx.HTTPTransport()], ids=["default", "HTTPTransport"])
def test_only_a_mock_transport_is_accepted_even_with_a_gate(real):
    for gate in (None, Gate()):
        with pytest.raises(ProviderGateUnavailable):
            make_transport(http_transport=real, gate=gate)
        with pytest.raises(ProviderGateUnavailable):
            Transport(HOST, allowed_hosts=endpoints.ALLOWED_HOSTS, endpoints=endpoints.ENDPOINTS,
                      http_transport=real, gate=gate)


@pytest.mark.parametrize("url", ["https://api.coingecko.com", "https://example.com", "http://data-api.binance.vision",
                                 "https://data-api.binance.vision:8443", "https://u@data-api.binance.vision"])
def test_the_host_allowlist_is_enforced(url):
    with pytest.raises(ValueError):
        build([], base_url=url)


@pytest.mark.parametrize("path", ["/api/v3/order", "/api/v3/depth", "/api/v3/time/", "api/v3/time", "/"])
def test_the_endpoint_allowlist_is_enforced_before_any_request(path):
    transport, server, _ = build([])
    with pytest.raises(ValueError):
        transport.get_json(path)
    assert server.requests == []


@pytest.mark.parametrize("name", ["signature", "timestamp", "recvWindow", "apiKey", "api_key", "listenKey"])
def test_credential_style_parameters_are_refused_before_any_request(name):
    assert name.lower() in FORBIDDEN_PARAMS
    transport, server, _ = build([])
    with pytest.raises(ValueError):
        transport.get_json(TIME, {name: "x"})
    assert server.requests == []


def test_every_request_is_a_get_with_fixed_harmless_headers():
    _, server, _, run = call(ok({}))
    run()
    request = server.requests[0]
    assert request.method == "GET" and request.content == b""
    assert request.headers["accept"] == "application/json"
    assert request.headers["user-agent"] == "quant-os-market-data/1"
    assert set(request.headers) == {"host", "accept", "user-agent", "accept-encoding", "connection"}


def test_redirects_are_not_followed_and_the_environment_is_ignored():
    transport, server, _, run = call(status(302, headers={"location": "https://example.com/x"}))
    with pytest.raises(ProviderError):
        run()
    assert len(server.requests) == 1
    assert transport._client.follow_redirects is False and transport._client.trust_env is False


def test_the_size_cap_applies_to_declared_and_undeclared_bodies():
    policy = HttpPolicy(max_body_bytes=10)
    *_, run = call(body(b"[" + b" " * 20 + b"]"), policy=policy)
    with pytest.raises(MalformedResponse, match="declares"):
        run()

    def stream(_request):
        return httpx.Response(200, content=iter([b"[1,", b"2,3,4,5,6,7,8,9]"]))

    *_, run = call(stream, policy=policy)
    with pytest.raises(MalformedResponse, match="larger than 10"):
        run()


def test_429_is_not_retried_in_the_call():
    gate = Gate()
    _, server, fake, run = call(status(429, headers={"retry-after": "7"}), gate=gate)
    with pytest.raises(RateLimited) as raised:
        run()
    assert raised.value.retry_after_s == 7 and len(server.requests) == 1 and fake.sleeps == []
    assert gate.records == [429]


def test_418_bans_locally_and_later_calls_send_nothing():
    gate = Gate()
    _, server, _, run = call(status(418, headers={"retry-after": "300"}), gate=gate)
    for _ in range(2):
        with pytest.raises(ProviderBanned):
            run()
    assert len(server.requests) == 1 and gate.records == [418]


def test_451_is_raised_once():
    gate = Gate()
    _, server, fake, run = call(status(451), gate=gate)
    with pytest.raises(GeoRestricted):
        run()
    assert len(server.requests) == 1 and fake.sleeps == [] and gate.records == [451]


def test_5xx_retries_are_bounded_and_the_gate_is_checked_on_every_attempt():
    gate = Gate()
    _, server, fake, run = call(*[status(503)] * 4, gate=gate)
    with pytest.raises(ProviderUnavailable):
        run()
    assert len(server.requests) == 4 and fake.sleeps == [0.5, 1.0, 2.0] and gate.checks == [TIME] * 4


def test_the_total_deadline_bounds_the_call():
    fake = FakeTime()
    _, server, _, run = call(*[status(503)] * 4, fake=fake, policy=HttpPolicy(deadline_s=1.0))
    start = fake.now
    with pytest.raises(ProviderUnavailable, match="deadline"):
        run()
    assert fake.now - start < 1.0 and len(server.requests) == 2
