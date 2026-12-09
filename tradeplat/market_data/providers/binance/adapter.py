"""Binance public Spot REST adapter (Milestone 2.2): HTTP transport + parsing + pagination, nothing else.

CONTRACT
  * Public market data only: server time, exchange information, klines, 24h tickers. No credentials, no private or
    trading endpoints exist in this package (the transport would refuse them).
  * It RETURNS data; it never stores it, never decides a candle is closed and never updates sync state. Pass the
    candles to `normalize_batch` (closure, duplicates, conflicts) and then to the repository. The newest candle
    Binance returns is usually still forming: it is returned like any other and `normalize_batch` drops it.
  * `end_ms` is an INCLUSIVE upper bound on a candle's OPEN time: a candle opening at `end_ms` is requested and
    accepted; one opening after it is a malformed reply. `start_ms` and `end_ms` must lie on the timeframe's grid.
  * Pagination is bounded by `max_pages` and `max_candles`. If a limit stops it early the result says so
    (`truncated=True`, `next_start_ms` to resume from); it never loops without end.
  * Symbols must be given explicitly (at most 20) for exchange information and tickers: no fetch-all.
"""
import json
import re
import time
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from typing import Any, Protocol

import httpx

from tradeplat.core.timeframes import Timeframe
from tradeplat.market_data.closure import ClockMeasurementRejected, ClockOffset, measure_offset
from tradeplat.market_data.models import SYMBOL_PATTERN, Candle, Ticker
from tradeplat.market_data.providers.base import (
    CandlesResult,
    MalformedResponse,
    RequestGate,
    SymbolsResult,
    UnsupportedSymbol,
)
from tradeplat.market_data.providers.binance import endpoints, parsing
from tradeplat.market_data.providers.binance.intervals import to_binance
from tradeplat.market_data.providers.http import HttpPolicy, JsonResponse, Transport

DEFAULT_MAX_PAGES = 200
DEFAULT_MAX_CANDLES = 200_000
HARD_MAX_PAGES = 500
HARD_MAX_CANDLES = 500_000
_SYMBOL = re.compile(SYMBOL_PATTERN)


class JsonGetter(Protocol):
    def get_json(self, path: str, params: Mapping[str, str | int] | None = None) -> JsonResponse: ...


def make_transport(
    base_url: str = endpoints.DEFAULT_BASE_URL,
    *,
    policy: HttpPolicy | None = None,
    http_transport: httpx.BaseTransport | None = None,
    gate: RequestGate | None = None,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    rng: Callable[[], float] | None = None,
) -> Transport:
    """A transport locked to Binance's public endpoints on one allowlisted host (no automatic failover)."""
    extra: dict[str, Any] = {} if rng is None else {"rng": rng}
    return Transport(base_url, allowed_hosts=endpoints.ALLOWED_HOSTS, endpoints=endpoints.ENDPOINTS, policy=policy,
                     http_transport=http_transport, gate=gate, clock=clock, sleep=sleep, **extra)


def validate_symbols(symbols: Sequence[str]) -> list[str]:
    """Upper-case exchange symbols, no duplicates, 1..20 of them. Anything else is refused before any request."""
    if isinstance(symbols, str):
        raise UnsupportedSymbol("pass a list of symbols, not a single string")
    out: list[str] = []
    for s in symbols:
        if not isinstance(s, str) or not _SYMBOL.fullmatch(s):
            raise UnsupportedSymbol(f"{s!r} is not a valid symbol (upper-case letters and digits, 2-20 characters)")
        if s not in out:
            out.append(s)
    if not 1 <= len(out) <= endpoints.MAX_SYMBOLS_PER_REQUEST:
        raise UnsupportedSymbol(f"between 1 and {endpoints.MAX_SYMBOLS_PER_REQUEST} symbols are required")
    return out


def _symbols_param(symbols: Sequence[str]) -> str:
    return json.dumps(list(symbols), separators=(",", ":"))


def _int_arg(value: object, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be an integer number of milliseconds")
    return value


class BinanceSpotAdapter:
    def __init__(
        self,
        http: JsonGetter,
        *,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
        local_ms: Callable[[], int] = lambda: time.time_ns() // 1_000_000,
    ) -> None:
        self._http, self._now, self._local_ms = http, now, local_ms

    # --- clock ---

    def server_time(self) -> ClockOffset:
        """Exchange clock minus local clock, measured with the existing round-trip rule (closure.measure_offset).

        Raises ClockMeasurementRejected for a slow request (over the round-trip limit), a clock that went backwards,
        a non-positive server time or an implausible offset. Callers must then treat the cycle as having no clock.
        """
        before = self._local_ms()
        reply = self._http.get_json(endpoints.TIME)
        after = self._local_ms()
        data = reply.data
        if not isinstance(data, dict):
            raise MalformedResponse("server time reply is not an object", endpoint=endpoints.TIME)
        offset = measure_offset(parsing.integer(data.get("serverTime"), "serverTime", endpoints.TIME), before, after)
        if not offset.is_plausible:
            raise ClockMeasurementRejected(f"exchange clock differs from ours by {offset.offset_ms} ms")
        return offset

    # --- symbols and tickers ---

    def symbols(self, symbols: Sequence[str]) -> SymbolsResult:
        wanted = validate_symbols(symbols)
        reply = self._http.get_json(endpoints.EXCHANGE_INFO, {"symbols": _symbols_param(wanted)})
        return parsing.parse_exchange_info(reply.data, requested=wanted, fetched_at=self._now())

    def tickers(self, symbols: Sequence[str]) -> tuple[Ticker, ...]:
        wanted = validate_symbols(symbols)
        reply = self._http.get_json(endpoints.TICKER_24H, {"symbols": _symbols_param(wanted)})
        return parsing.parse_tickers(reply.data, requested=wanted, fetched_at=self._now())

    # --- history ---

    def candles(
        self,
        symbol: str,
        timeframe: Timeframe,
        *,
        start_ms: int,
        end_ms: int,
        max_pages: int = DEFAULT_MAX_PAGES,
        max_candles: int = DEFAULT_MAX_CANDLES,
    ) -> CandlesResult:
        (wanted,) = validate_symbols([symbol])
        interval = to_binance(timeframe)
        start_ms, end_ms = _int_arg(start_ms, "start_ms"), _int_arg(end_ms, "end_ms")
        if not (timeframe.is_aligned(start_ms) and timeframe.is_aligned(end_ms)):
            raise ValueError(f"start_ms and end_ms must be {timeframe.value} candle open times")
        if start_ms > end_ms:
            raise ValueError("start_ms is after end_ms")
        if not 1 <= _int_arg(max_pages, "max_pages") <= HARD_MAX_PAGES:
            raise ValueError(f"max_pages must be between 1 and {HARD_MAX_PAGES}")
        if not 1 <= _int_arg(max_candles, "max_candles") <= HARD_MAX_CANDLES:
            raise ValueError(f"max_candles must be between 1 and {HARD_MAX_CANDLES}")

        out: list[Candle] = []
        pages = 0
        cursor = start_ms
        while cursor <= end_ms:
            if pages >= max_pages or len(out) >= max_candles:
                return CandlesResult(tuple(out), pages, truncated=True, next_start_ms=cursor)
            limit = min(endpoints.KLINE_LIMIT, max_candles - len(out))  # never ask for more than the allowance left
            reply = self._http.get_json(endpoints.KLINES, {
                "symbol": wanted, "interval": interval, "startTime": cursor, "endTime": end_ms,
                "limit": limit,
            })
            pages += 1
            page = parsing.parse_klines(reply.data, symbol=wanted, timeframe=timeframe, fetched_at=self._now())
            if len(page) > limit:
                raise MalformedResponse(
                    f"{len(page)} candles returned for a limit of {limit}", endpoint=endpoints.KLINES)
            for c in page:  # a reply outside the requested range is not trustworthy at all
                if not cursor <= c.open_time_ms <= end_ms:
                    raise MalformedResponse(
                        f"candle opening at {c.open_time_ms} is outside the requested range {cursor}..{end_ms}",
                        endpoint=endpoints.KLINES)
            out.extend(page)
            if len(page) < limit:  # a short (or empty) page: nothing more up to end_ms
                return CandlesResult(tuple(out), pages, truncated=False, next_start_ms=None)
            cursor = max(c.open_time_ms for c in page) + timeframe.duration_ms  # strictly beyond the old cursor
        return CandlesResult(tuple(out), pages, truncated=False, next_start_ms=None)
