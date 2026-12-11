"""OFFLINE-ONLY transport for CoinGecko-style asset metadata (M2-C6b-3).

There is no real CoinGecko access here: no host, path, limit or response shape has been verified with the provider.
The factory accepts only hosts under the reserved `.test` / `.invalid` names and paths under `/synthetic/`, and the
shared `Transport` accepts only `httpx.MockTransport`. There is no request gate, so a 429 / 418 / 451 is remembered in
memory by one transport object only: this is NOT persistent rate-limit protection.
"""
import re
from collections.abc import Callable
from typing import Any

import httpx

from tradeplat.market_data.providers.coingecko.parsing import MAX_PAYLOAD_BYTES
from tradeplat.market_data.providers.http import HttpPolicy, Transport

# The whole URL must match: no user info, port, path, query, IP address or trailing dot can get through.
_BASE_URL = re.compile(r"https://((?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)*(?:test|invalid))/?")
_PATH = re.compile(r"/synthetic(?:/[a-z0-9-]+)+")
# PROVISIONAL offline values chosen to be cautious. They are NOT CoinGecko's published limits.
PROVISIONAL_POLICY = HttpPolicy(weight_budget_per_min=5, max_retries=2, deadline_s=20.0,
                                max_body_bytes=MAX_PAYLOAD_BYTES)


def raw_body(body: bytes) -> bytes:
    """Hand the bytes to the metadata parser untouched, so no number is ever read as a binary float."""
    return body


def make_offline_transport(
    base_url: str,
    *,
    path: str,
    http_transport: httpx.MockTransport,
    policy: HttpPolicy = PROVISIONAL_POLICY,
    clock: Callable[[], float] | None = None,
    sleep: Callable[[float], None] | None = None,
    rng: Callable[[], float] | None = None,
) -> Transport:
    host = _BASE_URL.fullmatch(base_url)
    if host is None:
        raise ValueError("only an https URL on a reserved .test or .invalid host is accepted (offline code)")
    if not _PATH.fullmatch(path):
        raise ValueError("only a path under /synthetic/ is accepted (offline code)")
    injected: dict[str, Any] = {k: v for k, v in (("clock", clock), ("sleep", sleep), ("rng", rng)) if v is not None}
    return Transport(base_url, allowed_hosts=frozenset({host[1]}), endpoints={path: lambda _query: 1}, policy=policy,
                     http_transport=http_transport, body_decoder=raw_body, **injected)
