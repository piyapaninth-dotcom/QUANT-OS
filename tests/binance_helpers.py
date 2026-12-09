"""Shared builders for the Binance adapter tests: fake time, a scripted mock server and synthetic payloads."""
import json
from collections.abc import Callable, Iterable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

from tradeplat.core.timeframes import Timeframe
from tradeplat.market_data.providers.base import MalformedResponse  # noqa: F401  (re-exported for the tests)
from tradeplat.market_data.providers.binance.adapter import make_transport
from tradeplat.market_data.providers.http import HttpPolicy, JsonResponse, Transport

FIXTURES = Path(__file__).parent / "fixtures" / "binance" / "recorded"
HOSTS = ("data-api", "api")
FETCHED = datetime(2026, 12, 7, 13, 0, 5, tzinfo=UTC)


def recorded(host: str, name: str) -> Any:
    return json.loads((FIXTURES / host / f"{name}.json").read_text())


class FakeTime:
    """A clock that only moves when somebody sleeps, so every wait is exact and nothing really waits."""

    def __init__(self, start: float = 1_000.0) -> None:
        self.now = start
        self.sleeps: list[float] = []

    def clock(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


def ok(data: Any, headers: dict[str, str] | None = None) -> httpx.Response:
    return httpx.Response(200, content=json.dumps(data).encode(), headers=headers)


def status(code: int, body: Any = None, headers: dict[str, str] | None = None) -> httpx.Response:
    content = b"" if body is None else json.dumps(body).encode()
    return httpx.Response(code, content=content, headers=headers)


class Server:
    """A scripted exchange: each request takes the next reply (a Response, or an exception to raise)."""

    def __init__(self, replies: Iterable[httpx.Response | Exception | Callable[[httpx.Request], httpx.Response]]):
        self._replies = list(replies)
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if not self._replies:
            raise AssertionError(f"unexpected extra request: {request.url}")
        reply = self._replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply(request) if callable(reply) else reply

    @property
    def params(self) -> list[dict[str, str]]:
        return [dict(r.url.params) for r in self.requests]

    @property
    def exhausted(self) -> bool:
        return not self._replies


def build(
    replies: Iterable[Any], *, policy: HttpPolicy | None = None, base_url: str = "https://data-api.binance.vision",
    rng_value: float = 0.5, fake: FakeTime | None = None, gate: Any = None,
) -> tuple[Transport, Server, FakeTime]:
    fake = fake or FakeTime()
    server = Server(replies)
    transport = make_transport(base_url, policy=policy, http_transport=httpx.MockTransport(server), clock=fake.clock,
                               sleep=fake.sleep, rng=lambda: rng_value, gate=gate)
    return transport, server, fake


class FakeHttp:
    """Stands in for the transport when the test is about the adapter: replies with prepared payloads."""

    def __init__(self, *payloads: Any) -> None:
        self.payloads = list(payloads)
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def get_json(self, path: str, params: Any = None) -> JsonResponse:
        self.calls.append((path, dict(params or {})))
        if not self.payloads:
            raise AssertionError(f"unexpected extra request to {path}")
        return JsonResponse(self.payloads.pop(0), 200, None, 0.0)


# --- synthetic payloads ---

def kline_row(open_ms: int, tf: Timeframe = Timeframe.H1, *, o: str = "100", h: str = "110", low: str = "90",
              c: str = "105", v: str = "12.5", qv: str = "1300.25", trades: int = 42, **over: Any) -> list[Any]:
    row: list[Any] = [open_ms, o, h, low, c, v, open_ms + tf.duration_ms - 1, qv, trades, "6.25", "650.1", "0"]
    for index, value in over.items():
        row[int(index.removeprefix("f"))] = value  # e.g. f4="1e-8" replaces field 4
    return row


def klines(first_ms: int, count: int, tf: Timeframe = Timeframe.H1) -> list[list[Any]]:
    return [kline_row(first_ms + i * tf.duration_ms, tf) for i in range(count)]


def filters(*, tick: str = "0.01", lot_min: str = "0.00001", lot_max: str = "9000", step: str = "0.00001",
            notional: str | None = "5", notional_type: str = "NOTIONAL") -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = [
        {"filterType": "PRICE_FILTER", "minPrice": tick, "maxPrice": "1000000", "tickSize": tick},
        {"filterType": "LOT_SIZE", "minQty": lot_min, "maxQty": lot_max, "stepSize": step},
    ]
    if notional is not None:
        out.append({"filterType": notional_type, "minNotional": notional})
    return out


def symbol_entry(symbol: str = "BTCUSDT", *, status_: str = "TRADING", spot: bool | object = True, base: str = "BTC",
                 quote: str = "USDT", flt: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    return {"symbol": symbol, "status": status_, "baseAsset": base, "quoteAsset": quote, "isSpotTradingAllowed": spot,
            "filters": filters() if flt is None else flt}


def ticker_item(symbol: str = "BTCUSDT", **over: Any) -> dict[str, Any]:
    item = {"symbol": symbol, "priceChangePercent": "-1.250", "lastPrice": "100.50", "bidPrice": "100.49",
            "askPrice": "100.51", "volume": "1234.5", "quoteVolume": "123456.75", "closeTime": 1_796_636_757_010}
    item.update(over)
    return item
