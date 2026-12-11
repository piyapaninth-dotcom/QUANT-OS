"""M2-C6b-2: the per-instance decoder for successful bodies. Every reply is scripted; nothing uses the network."""
import inspect
from datetime import UTC, datetime

import httpx
import pytest

from tests.binance_helpers import FakeTime, Server, ok, status
from tradeplat.market_data.providers.base import (
    GeoRestricted,
    MalformedResponse,
    ProviderBanned,
    ProviderError,
    ProviderUnavailable,
    RateLimited,
    UnsupportedSymbol,
)
from tradeplat.market_data.providers.binance import endpoints
from tradeplat.market_data.providers.binance.adapter import make_transport
from tradeplat.market_data.providers.coingecko.parsing import MetadataError, parse_asset_metadata
from tradeplat.market_data.providers.http import HttpPolicy, Transport, parse_json

TIME = endpoints.TIME


class Spy:
    """A raw passthrough decoder that remembers every body it was given."""

    def __init__(self):
        self.seen = []

    def __call__(self, body):
        self.seen.append(body)
        return body


def build(replies, decoder, **kw):
    server, fake = Server(replies), FakeTime()
    transport = Transport("https://data-api.binance.vision", allowed_hosts=endpoints.ALLOWED_HOSTS,
                          endpoints=endpoints.ENDPOINTS, http_transport=httpx.MockTransport(server),
                          clock=fake.clock, sleep=fake.sleep, rng=lambda: 0.5, body_decoder=decoder, **kw)
    return transport, server


def raw(content, code=200):
    return httpx.Response(code, content=content)


def test_the_decoder_is_a_keyword_only_parameter_that_defaults_to_the_strict_parser():
    parameter = inspect.signature(Transport.__init__).parameters["body_decoder"]
    assert parameter.kind is inspect.Parameter.KEYWORD_ONLY and parameter.default is parse_json
    assert "body_decoder" not in inspect.signature(make_transport).parameters
    transport = make_transport(http_transport=httpx.MockTransport(Server([])))
    assert transport._body_decoder is parse_json


@pytest.mark.parametrize("bad", [None, "parse_json", 1, True, object(), [parse_json]], ids=repr)
def test_a_decoder_that_cannot_be_called_is_refused_at_construction(bad):
    with pytest.raises(TypeError, match="body_decoder"):
        build([], bad)


@pytest.mark.parametrize("content", [b'{"a": 1.50}', b'[1e400, -0.0, NaN]', b"\xff\xfe\x00", b"", b'{"a":1,"a":2}',
                                     b"\xef\xbb\xbf{}"], ids=repr)
def test_a_passthrough_decoder_gets_the_exact_bytes_once_and_no_number_is_converted(content):
    spy = Spy()
    transport, server = build([raw(content)], spy)
    data = transport.get_json(TIME).data
    assert type(data) is bytes and data == content and spy.seen == [content] and len(server.requests) == 1


def test_the_decoder_gets_a_chunked_body_whole_and_behaves_the_same_every_time():
    spy = Spy()

    def chunked(_request):
        return httpx.Response(200, content=iter([b'{"a":', b" 1.5", b"}"]))

    transport, _ = build([chunked, chunked], spy)
    assert transport.get_json(TIME).data == transport.get_json(TIME).data == b'{"a": 1.5}'
    assert spy.seen == [b'{"a": 1.5}'] * 2


def test_the_decoder_belongs_to_one_instance():
    other = make_transport(http_transport=httpx.MockTransport(Server([raw(b'{"a": 1.5}')])))
    build([], Spy())
    with pytest.raises(MalformedResponse):
        other.get_json(TIME)


@pytest.mark.parametrize("content", [b"\xff", b'[{"id": "bitcoin", "id": "bitcoin"}]', b"{"], ids=repr)
def test_the_coingecko_parser_rejects_bad_bytes_by_itself(content):
    transport, _ = build([raw(content)], Spy())
    with pytest.raises(MetadataError):
        parse_asset_metadata(transport.get_json(TIME).data, ["BTC"], datetime(2026, 12, 1, tzinfo=UTC))


@pytest.mark.parametrize("failure", [ValueError("bad"), RecursionError("deep"),
                                     UnicodeDecodeError("utf-8", b"\xff", 0, 1, "bad")], ids=lambda e: type(e).__name__)
def test_a_decoder_failure_is_a_malformed_response_and_is_never_retried(failure):
    def fail(_body):
        raise failure

    transport, server = build([raw(b"x"), ok({})], fail)
    with pytest.raises(MalformedResponse) as raised:
        transport.get_json(TIME)
    assert raised.value.__cause__ is failure and len(server.requests) == 1


@pytest.mark.parametrize(("code", "error"), [(429, RateLimited), (418, ProviderBanned), (451, GeoRestricted),
                                             (503, ProviderUnavailable)])
def test_the_decoder_never_sees_an_error_reply(code, error):
    spy = Spy()
    transport, _ = build([status(code)] * 4, spy)
    with pytest.raises(error):
        transport.get_json(TIME)
    assert spy.seen == []


def test_error_bodies_keep_the_strict_parser_whatever_the_decoder_is():
    spy = Spy()
    transport, _ = build([status(400, {"code": -1121, "msg": "x"}), raw(b'{"code": -1121, "x": 1.5}', 400)], spy)
    with pytest.raises(UnsupportedSymbol):
        transport.get_json(TIME)
    with pytest.raises(ProviderError, match="exchange code None"):
        transport.get_json(TIME)
    assert spy.seen == []


@pytest.mark.parametrize("chunked", [False, True], ids=["declared", "undeclared"])
def test_an_oversized_body_never_reaches_the_decoder(chunked):
    spy = Spy()

    def reply(_request):
        return httpx.Response(200, content=iter([b"x" * 6, b"x" * 6]) if chunked else b"x" * 12)

    transport, server = build([reply], spy, policy=HttpPolicy(max_body_bytes=11))
    with pytest.raises(MalformedResponse, match="larger than" if chunked else "declares"):
        transport.get_json(TIME)
    assert spy.seen == [] and len(server.requests) == 1


def test_a_body_at_the_limit_is_passed_through_whole():
    spy = Spy()
    transport, _ = build([raw(b"x" * 11)], spy, policy=HttpPolicy(max_body_bytes=11))
    assert transport.get_json(TIME).data == b"x" * 11


@pytest.mark.parametrize("name", ["x_cg_demo_api_key", "x_cg_pro_api_key", "X_CG_DEMO_API_KEY", "x_Cg_Pro_Api_Key"])
def test_coingecko_key_parameters_are_refused_before_any_request(name):
    transport, server = build([], Spy())
    with pytest.raises(ValueError, match="never sent") as raised:
        transport.get_json(TIME, {name: "SECRETVALUE"})
    assert server.requests == [] and "SECRETVALUE" not in str(raised.value)
