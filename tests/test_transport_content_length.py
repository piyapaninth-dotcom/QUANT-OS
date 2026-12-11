"""M2: the declared-size pre-check reads ASCII digits only and never raises an untyped error. The streamed byte count
stays the real limit. Every reply is scripted; nothing uses the network."""
import httpx
import pytest

from tests.binance_helpers import build
from tradeplat.market_data.providers.base import MalformedResponse
from tradeplat.market_data.providers.binance import endpoints
from tradeplat.market_data.providers.http import HttpPolicy

LIMIT = 10
SMALL, EXACT, OVER = b"[1]", b"[" + b" " * 8 + b"]", b"[" + b" " * 9 + b"]"
# superscript two, Arabic-Indic 99, fullwidth 99, mixed, circled one
UNICODE = ["²", "٩٩", "９９", "9٩", "①"]
IGNORED = ["", " ", "+99", "-99", "99.0", " 99", "99 ", "9_9", "0x63", "99, 99", "abc", *UNICODE]


def get(declared, content):
    """One scripted reply whose Content-Length is `declared` (None: no header), whatever the body really holds."""
    def reply(_request):
        headers = [] if declared is None else [(b"content-length", declared.encode("utf-8"))]
        return httpx.Response(200, headers=headers, content=iter([content[:5], content[5:]]))

    transport, server, fake = build([reply], policy=HttpPolicy(max_body_bytes=LIMIT))
    try:
        return transport.get_json(endpoints.TIME).data
    finally:
        assert len(server.requests) == 1 and fake.sleeps == []  # never retried


@pytest.mark.parametrize("declared", [None, "0", "3", "10", "010", "0" * 5000 + "3", *IGNORED], ids=ascii)
def test_a_body_within_the_limit_is_read_when_the_declaration_is_fine_or_unreadable(declared):
    assert get(declared, SMALL) == [1]


def test_a_body_of_exactly_the_limit_is_read():
    assert get(str(LIMIT), EXACT) == []


@pytest.mark.parametrize("declared", ["11", "0011", "99999999", "9" * 5000], ids=lambda d: f"{d[:12]}x{len(d)}")
def test_a_declared_size_over_the_limit_is_refused_even_when_the_body_is_small(declared):
    with pytest.raises(MalformedResponse, match="declares") as raised:
        get(declared, SMALL)
    assert len(str(raised.value)) < 120


@pytest.mark.parametrize("declared", [None, "3", *IGNORED], ids=ascii)
def test_no_declaration_can_lift_the_streamed_limit(declared):
    with pytest.raises(MalformedResponse, match="larger than"):
        get(declared, OVER)
