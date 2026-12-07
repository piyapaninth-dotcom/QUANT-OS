"""What the rest of QUANT OS may know about an exchange adapter: canonical models, results and errors.

Nothing here mentions a particular exchange's response format. A provider (Binance now, Bybit later) implements
`MarketDataProvider`; the 2.3 worker depends only on this module.

Adapters never decide whether a candle is closed and never write to the database: `closure.py` / `validation.py`
judge what a provider returns, and storage is the repository's job.
"""
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Protocol

from tradeplat.core.timeframes import Timeframe
from tradeplat.market_data.closure import ClockOffset
from tradeplat.market_data.models import Candle, SymbolInfo, Ticker

# --- errors ---

class ProviderError(Exception):
    """Base class. Messages are short and never contain headers, credentials or full response bodies."""

    def __init__(self, message: str, *, endpoint: str | None = None) -> None:
        super().__init__(message if endpoint is None else f"{endpoint}: {message}")
        self.endpoint = endpoint


class ProviderUnavailable(ProviderError):
    """Network failure, timeout or server error that did not clear within the bounded retries."""


class RateLimited(ProviderError):
    """The exchange (HTTP 429) or our own weight budget says: wait. `retry_after_s` is how long."""

    def __init__(self, message: str, *, retry_after_s: float, endpoint: str | None = None) -> None:
        super().__init__(message, endpoint=endpoint)
        self.retry_after_s = retry_after_s


class ProviderBanned(ProviderError):
    """HTTP 418: this IP is banned. No further request is sent until `retry_after_s` has passed."""

    def __init__(self, message: str, *, retry_after_s: float, endpoint: str | None = None) -> None:
        super().__init__(message, endpoint=endpoint)
        self.retry_after_s = retry_after_s


class GeoRestricted(ProviderError):
    """HTTP 451: the exchange refuses this location. Never retried and never bypassed."""


class UnsupportedSymbol(ProviderError):
    """The symbol is malformed, unknown to the exchange, or has unusable trading rules."""


class UnsupportedInterval(ProviderError):
    """The timeframe cannot be requested from, or was not expected from, this exchange."""


class MalformedResponse(ProviderError):
    """The reply is not what the documented format promises. Nothing from that reply is used."""


# --- results ---

@dataclass(frozen=True)
class SymbolRejection:
    symbol: str
    reason: str


@dataclass(frozen=True)
class SymbolsResult:
    symbols: tuple[SymbolInfo, ...]
    rejected: tuple[SymbolRejection, ...]  # returned by the exchange but unusable (missing or invalid filters)


@dataclass(frozen=True)
class CandlesResult:
    """Candles in the order received, forming candle included, nothing validated. Pass them to `normalize_batch`."""
    candles: tuple[Candle, ...]
    pages: int
    truncated: bool  # a page or candle limit stopped the fetch before `end_ms`
    next_start_ms: int | None  # where to resume when truncated


class MarketDataProvider(Protocol):
    def server_time(self) -> ClockOffset: ...

    def symbols(self, symbols: Sequence[str]) -> SymbolsResult: ...

    def candles(
        self, symbol: str, timeframe: Timeframe, *, start_ms: int, end_ms: int, max_pages: int = ...,
        max_candles: int = ...,
    ) -> CandlesResult: ...

    def tickers(self, symbols: Sequence[str]) -> tuple[Ticker, ...]: ...
