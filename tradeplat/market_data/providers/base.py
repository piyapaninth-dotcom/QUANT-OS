"""What the rest of QUANT OS may know about an exchange adapter: canonical models, results and errors.

Nothing here mentions a particular exchange's response format. A provider (Binance now, Bybit later) implements
`MarketDataProvider`; the 2.3 worker depends only on this module.

Adapters never decide whether a candle is closed and never write to the database: `closure.py` / `validation.py`
judge what a provider returns, and storage is the repository's job.
"""
import re
from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol, runtime_checkable

from tradeplat.core.timeframes import Timeframe
from tradeplat.market_data.closure import ClockOffset
from tradeplat.market_data.models import Candle, SymbolInfo, Ticker

# --- errors ---

class ProviderError(Exception):
    """Base class. Messages are short and never contain headers, credentials or full response bodies.

    `request_sent` says whether a request reached the network (D-020):
      False = PROVEN not sent, for example a gate refusal made before any send;
      True  = sent, and an answer was read;
      None  = not classified, or unknown (a timeout may hide a request that was sent). This is the default, so every
              error that predates the classification keeps working. It must be read as "may have been sent".
    An unknown outcome is never an unsent one: only `request_sent is False` may be treated as "nothing was sent".
    """

    def __init__(self, message: str, *, endpoint: str | None = None, request_sent: bool | None = None) -> None:
        super().__init__(message if endpoint is None else f"{endpoint}: {message}")
        self.endpoint = endpoint
        self.request_sent = request_sent

    @property
    def proven_unsent(self) -> bool:
        return self.request_sent is False


class ProviderUnavailable(ProviderError):
    """Network failure, timeout or server error that did not clear within the bounded retries."""


class ProviderGateUnavailable(ProviderError):
    """The request gate cannot say whether a request is allowed, or could not save what it learned. Fail closed.

    `request_sent` is required, with no default: a refusal before a send is False, but a gate that fails while
    recording a reply that WAS received is True, so the caller must say which of the two this is.
    """

    def __init__(self, message: str, *, request_sent: bool, endpoint: str | None = None) -> None:
        super().__init__(message, endpoint=endpoint, request_sent=request_sent)


class RateLimited(ProviderError):
    """The exchange (HTTP 429) or our own weight budget says: wait. `retry_after_s` is how long."""

    def __init__(
        self, message: str, *, retry_after_s: float, endpoint: str | None = None, request_sent: bool | None = None
    ) -> None:
        super().__init__(message, endpoint=endpoint, request_sent=request_sent)
        self.retry_after_s = retry_after_s


class ProviderBanned(ProviderError):
    """HTTP 418: this IP is banned. No further request is sent until `retry_after_s` has passed."""

    def __init__(
        self, message: str, *, retry_after_s: float, endpoint: str | None = None, request_sent: bool | None = None
    ) -> None:
        super().__init__(message, endpoint=endpoint, request_sent=request_sent)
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


# --- the request gate (interface only, D-020): nothing calls it yet and no implementation exists ---

class RestrictionKind(StrEnum):
    RATE_LIMIT = "RATE_LIMIT"  # HTTP 429
    BAN = "BAN"  # HTTP 418
    GEO = "GEO"  # HTTP 451


class GateOutcome(StrEnum):
    SUCCESS = "SUCCESS"  # the last request was answered normally
    FAILED = "FAILED"  # the outcome is KNOWN to be a failure: nothing was sent, or an error reply was read
    UNKNOWN = "UNKNOWN"  # a request may have been sent and its answer was not read (a timeout): never treat as FAILED


class RetryAfterKind(StrEnum):
    ABSENT = "ABSENT"
    VALID = "VALID"  # 1 to 9 ASCII digits, value >= 1
    UNREADABLE = "UNREADABLE"  # present but anything else: "0", a date, text, several values, 10+ digits


@dataclass(frozen=True)
class RetryAfter:
    kind: RetryAfterKind
    seconds: int | None = None  # set only when VALID


def classify_retry_after(raw: str | None) -> RetryAfter:
    """None means the header was absent. Anything present must be 1 to 9 ASCII digits with a value of at least 1."""
    if raw is None:
        return RetryAfter(RetryAfterKind.ABSENT)
    text = raw.strip()
    if re.fullmatch(r"[0-9]{1,9}", text) and int(text) >= 1:
        return RetryAfter(RetryAfterKind.VALID, int(text))
    return RetryAfter(RetryAfterKind.UNREADABLE)


@runtime_checkable
class RequestGate(Protocol):
    """What the transport will ask before every real request and tell after it. A gate fails closed: any doubt means
    it raises, and no request is sent. Implementations live outside this package (providers/ imports no database)."""

    def check(self, path: str) -> None:
        """Raise if a request to `path` may not be sent now (RateLimited, ProviderBanned, GeoRestricted with
        request_sent=False, or ProviderGateUnavailable). Returning means: this one request may be sent."""
        ...

    def record(self, kind: RestrictionKind, http_status: int, retry_after: RetryAfter) -> None:
        """Remember a restriction the provider just reported. `retry_after` says explicitly whether the header was
        ABSENT, VALID (with its seconds) or UNREADABLE. Called before the matching error is raised."""
        ...

    def finish(self, outcome: GateOutcome) -> None:
        """The caller's cycle or session is over, with this outcome."""
        ...


class MarketDataProvider(Protocol):
    def server_time(self) -> ClockOffset: ...

    def symbols(self, symbols: Sequence[str]) -> SymbolsResult: ...

    def candles(
        self, symbol: str, timeframe: Timeframe, *, start_ms: int, end_ms: int, max_pages: int = ...,
        max_candles: int = ...,
    ) -> CandlesResult: ...

    def tickers(self, symbols: Sequence[str]) -> tuple[Ticker, ...]: ...
