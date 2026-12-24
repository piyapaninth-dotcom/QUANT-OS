"""A bounded, OFFLINE backfill pass for ONE series (M2-C2c). Not a worker: nothing here repeats it.

Truth comes from committed candle storage, never from a cursor: each call reads the stored gaps of the explicit target
range, lets the pure planner (backfill_plan.py) cut the missing slots into at most `max_requests` pages, fetches each
page once, stores it through the fenced writer and then RE-READS storage. A slot counts as repaired only when that
re-read finds a candle for it. Nothing is invented, and a short, empty or truncated page is never read as "the exchange
has no such candle": absence is not recorded here, so those slots stay missing and are planned again next time.

`run_backfill_on` uses a client the caller opened (the gated session of D-038). `run_backfill` is
OFFLINE. As in D-019 and the multi-series pass the caller gives a plain synchronous reply function and the transport is
built here over `httpx.MockTransport`: no real network is reachable. Provider restrictions (429, 418, 451, gate) stop
the pass and no later request is sent.

LEASE. The caller acquires and releases. The lease is renewed before the server-time request, before every page request
and before every write; no database transaction is open during a request (gap reads use their own short session).
`LeaseLost` and `CommitOutcomeUnknown` are raised at once and the report is lost; after an unknown commit nothing is
retried: the next call re-reads storage and plans only what is still missing.

SYNC STATE. Writing through `store_batch_fenced` also refreshes `sync_state` (high-water mark never moves backwards).
Page failures are NOT counted there: old history failing must not make the live series look unhealthy.

`target_end_ms` must be closed at the trusted instant, or the call is refused before any page is requested.
"""
import inspect
import logging
from collections.abc import Callable
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass
from enum import StrEnum

import httpx
from sqlalchemy import Engine
from sqlalchemy.exc import DBAPIError
from sqlalchemy.exc import TimeoutError as PoolTimeout
from sqlalchemy.orm import Session

from tradeplat.market_data.backfill_plan import (
    DEFAULT_MAX_REQUESTS,
    BackfillPlan,
    FetchRequest,
    InvalidBackfillInput,
    plan_backfill,
)
from tradeplat.market_data.closure import (
    MAX_ROUND_TRIP_MS,
    ClockMeasurementRejected,
    ClockOffset,
    exchange_now_ms,
    latest_closed_open_ms,
)
from tradeplat.market_data.lease import Lease, renew, store_batch_fenced
from tradeplat.market_data.models import Exchange
from tradeplat.market_data.providers.base import (
    GeoRestricted,
    ProviderBanned,
    ProviderError,
    ProviderGateUnavailable,
    RateLimited,
)
from tradeplat.market_data.providers.binance.adapter import BinanceSpotAdapter, JsonGetter, make_transport
from tradeplat.market_data.repository import Series, StoreResult, stored_gaps, sync_error_text
from tradeplat.market_data.trusted_clock import ClockRefusal, TrustedNow, trusted_now
from tradeplat.market_data.validation import Gap, normalize_batch

log = logging.getLogger(__name__)

Replies = Callable[[httpx.Request], httpx.Response]
DATABASE_ERRORS = (DBAPIError, PoolTimeout)
ALLOWED_SYMBOLS = ("BTCUSDT", "ETHUSDT")  # the same allowlist as the ingestion plan: no discovery
STOPPING = (RateLimited, ProviderBanned, GeoRestricted, ProviderGateUnavailable)


class BackfillStatus(StrEnum):
    COMPLETE = "COMPLETE"  # every gap of the target range is verified stored; nothing deferred or failed
    PARTIAL = "PARTIAL"  # something is still missing, deferred, failed or not attempted
    NO_DATA = "NO_DATA"  # every page came back empty: the slots stay missing (this is NOT proof of absence)
    PROVIDER_RESTRICTED = "PROVIDER_RESTRICTED"
    CLOCK_REFUSED = "CLOCK_REFUSED"
    DATABASE_FAILED = "DATABASE_FAILED"


class PageStatus(StrEnum):
    STORED = "STORED"
    NO_DATA = "NO_DATA"
    INCOMPLETE_FETCH = "INCOMPLETE_FETCH"  # a truncated page is not trusted and nothing of it is stored
    PROVIDER_FAILED = "PROVIDER_FAILED"
    CLOCK_REFUSED = "CLOCK_REFUSED"
    DATABASE_FAILED = "DATABASE_FAILED"
    NOT_ATTEMPTED = "NOT_ATTEMPTED"


@dataclass(frozen=True)
class PageReport:
    request: FetchRequest
    status: PageStatus
    stored: StoreResult | None = None
    missing_after: int | None = None  # slots of this page still missing in storage after the write
    verified_repaired: int | None = None  # request.slots - missing_after, from a storage re-read
    error: str | None = None


@dataclass(frozen=True)
class BackfillOutcome:
    status: BackfillStatus
    series: Series
    target: tuple[int, int]
    plan: BackfillPlan | None
    pages: tuple[PageReport, ...]
    initial_missing: int | None
    remaining_missing: int | None  # from the final storage re-read; None when it could not be read
    verified_repaired: int | None  # initial_missing - remaining_missing, from storage
    deferred_slots: int
    inserted: int
    already_stored: int
    conflicts: int
    rejected: int
    clock_history: TrustedNow | None
    clock_refusal: ClockRefusal | None = None
    provider_restriction: str | None = None
    retry_after_s: float | None = None
    error: str | None = None


class _Stop(Exception):
    def __init__(self, status: BackfillStatus, *, restriction: str | None = None, retry_after_s: float | None = None,
                 refusal: ClockRefusal | None = None, error: str | None = None) -> None:
        super().__init__(status.value)
        self.status, self.restriction, self.retry_after_s = status, restriction, retry_after_s
        self.refusal, self.error = refusal, error


def _read_gaps(engine: Engine, series: Series, start: int, end: int) -> tuple[Gap, ...]:
    exchange, symbol, timeframe = series
    with Session(engine) as s:  # one short read-only session, closed before any request
        return stored_gaps(s, exchange, symbol, timeframe, start, end)


def _missing(gaps: tuple[Gap, ...]) -> int:
    return sum(g.count for g in gaps)


def run_backfill(
    engine: Engine,
    lease: Lease,
    replies: Replies,
    series: Series,
    *,
    target_start_ms: int,
    target_end_ms: int,
    local_ms: Callable[[], int],
    previous: TrustedNow | None = None,
    max_requests: int = DEFAULT_MAX_REQUESTS,
) -> BackfillOutcome:
    if not inspect.isfunction(replies) or inspect.iscoroutinefunction(replies):
        raise TypeError("replies must be a plain synchronous function from httpx.Request to httpx.Response")

    def offline() -> AbstractContextManager[JsonGetter]:
        return make_transport(http_transport=httpx.MockTransport(replies), sleep=lambda _seconds: None)

    return _run(engine, lease, offline, series, target_start_ms, target_end_ms, local_ms, previous, max_requests)


def run_backfill_on(
    engine: Engine,
    lease: Lease,
    http: JsonGetter,
    series: Series,
    *,
    target_start_ms: int,
    target_end_ms: int,
    local_ms: Callable[[], int],
    previous: TrustedNow | None = None,
    max_requests: int = DEFAULT_MAX_REQUESTS,
) -> BackfillOutcome:
    """The same pass over a client the caller owns (D-038: the gated session). The caller closes it."""
    return _run(engine, lease, lambda: nullcontext(http), series, target_start_ms, target_end_ms, local_ms, previous,
                max_requests)


def _run(
    engine: Engine,
    lease: Lease,
    open_http: Callable[[], AbstractContextManager[JsonGetter]],
    series: Series,
    target_start_ms: int,
    target_end_ms: int,
    local_ms: Callable[[], int],
    previous: TrustedNow | None,
    max_requests: int,
) -> BackfillOutcome:
    plan_backfill(series, target_start_ms, target_end_ms, [], max_requests=max_requests)  # validates, no I/O
    exchange, symbol, timeframe = series
    if exchange is not Exchange.BINANCE or symbol not in ALLOWED_SYMBOLS:
        raise InvalidBackfillInput(f"{symbol!r} on {exchange!r} is not an allowed series")
    window = (target_start_ms, target_end_ms)
    pages: list[PageReport] = []
    plan: BackfillPlan | None = None
    initial: int | None = None
    history = previous
    stop: _Stop | None = None
    try:
        with open_http() as http:
            adapter = BinanceSpotAdapter(http, local_ms=local_ms)
            renew(engine, lease)
            offset = adapter.server_time()
            first = trusted_now(local_ms(), offset, previous)
            if isinstance(first, ClockRefusal):
                raise _Stop(BackfillStatus.CLOCK_REFUSED, refusal=first)
            history = first
            ceiling = exchange_now_ms(offset.measured_at_ms, offset)
            if ceiling is None:
                raise _Stop(BackfillStatus.CLOCK_REFUSED, refusal=ClockRefusal.OFFSET_NOT_TRUSTED)
            safe_now = min(first.effective_ms, ceiling - MAX_ROUND_TRIP_MS // 2)
            newest_closed = latest_closed_open_ms(timeframe, safe_now)
            if newest_closed is None or target_end_ms > newest_closed:
                raise InvalidBackfillInput("target_end_ms is not a closed candle at the trusted time")
            gaps = _read_gaps(engine, series, *window)
            initial = _missing(gaps)
            plan = plan_backfill(series, target_start_ms, target_end_ms, gaps, max_requests=max_requests)
            for request in plan.requests:
                report, history = _page(engine, lease, adapter, local_ms, offset, history, safe_now, series, request)
                pages.append(report)
    except _Stop as exc:
        stop = exc
    except ClockMeasurementRejected as exc:
        stop = _Stop(BackfillStatus.CLOCK_REFUSED, refusal=ClockRefusal.OFFSET_NOT_TRUSTED, error=type(exc).__name__)
    except ProviderError as exc:  # the server-time request itself failed
        stop = _provider_stop(exc)
    except DATABASE_ERRORS as exc:
        stop = _Stop(BackfillStatus.DATABASE_FAILED, error=sync_error_text(exc))
    if plan is not None:
        pages += [PageReport(r, PageStatus.NOT_ATTEMPTED) for r in plan.requests[len(pages):]]
    return _outcome(engine, series, window, plan, pages, initial, history, stop)


def _provider_stop(exc: ProviderError) -> _Stop:
    if isinstance(exc, RateLimited):
        return _Stop(BackfillStatus.PROVIDER_RESTRICTED, restriction="RATE_LIMITED", retry_after_s=exc.retry_after_s)
    if isinstance(exc, ProviderBanned):
        return _Stop(BackfillStatus.PROVIDER_RESTRICTED, restriction="BANNED", retry_after_s=exc.retry_after_s)
    if isinstance(exc, GeoRestricted):
        return _Stop(BackfillStatus.PROVIDER_RESTRICTED, restriction="GEO_RESTRICTED")
    if isinstance(exc, ProviderGateUnavailable):
        return _Stop(BackfillStatus.PROVIDER_RESTRICTED, restriction="GATE_UNAVAILABLE")
    return _Stop(BackfillStatus.PARTIAL, error=sync_error_text(exc))


def _page(
    engine: Engine, lease: Lease, adapter: BinanceSpotAdapter, local_ms: Callable[[], int], offset: ClockOffset,
    history: TrustedNow | None, safe_now: int, series: Series, request: FetchRequest,
) -> tuple[PageReport, TrustedNow | None]:
    def failed(status: PageStatus, error: BaseException | None = None) -> PageReport:
        return PageReport(request, status, error=sync_error_text(error) if error else None)

    try:
        renew(engine, lease)
        page = adapter.candles(request.symbol, request.timeframe, start_ms=request.start_ms, end_ms=request.end_ms,
                               max_pages=1, max_candles=request.slots)
        if page.truncated:  # never trusted as complete, nothing of it is stored
            return failed(PageStatus.INCOMPLETE_FETCH), history
        second = trusted_now(local_ms(), offset, history)
        if isinstance(second, ClockRefusal):
            raise _Stop(BackfillStatus.CLOCK_REFUSED, refusal=second)
        history = second
        batch = normalize_batch(list(page.candles), safe_now)
        if not (batch.accepted or batch.rejected or batch.conflicts):
            return failed(PageStatus.NO_DATA), history  # an empty page is not evidence of absence
        renew(engine, lease)
        result = store_batch_fenced(engine, lease, batch, series=series)
        after = _missing(_read_gaps(engine, series, request.start_ms, request.end_ms))
    except STOPPING as exc:
        raise _provider_stop(exc) from exc
    except ProviderError as exc:  # this page only
        return failed(PageStatus.PROVIDER_FAILED, exc), history
    except DATABASE_ERRORS as exc:
        raise _Stop(BackfillStatus.DATABASE_FAILED, error=sync_error_text(exc)) from exc
    return PageReport(request, PageStatus.STORED, stored=result, missing_after=after,
                      verified_repaired=request.slots - after), history


def _outcome(engine: Engine, series: Series, window: tuple[int, int], plan: BackfillPlan | None,
             pages: list[PageReport], initial: int | None, history: TrustedNow | None,
             stop: _Stop | None) -> BackfillOutcome:
    remaining: int | None = None
    if initial is not None:
        try:
            remaining = _missing(_read_gaps(engine, series, *window))
        except DATABASE_ERRORS as exc:
            log.error("the final gap read failed (%s)", sync_error_text(exc))
    repaired = None if remaining is None or initial is None else initial - remaining
    stored = [p.stored for p in pages if p.stored is not None]
    deferred = plan.deferred_slots if plan else 0
    if stop is not None:
        status = stop.status
    elif pages and all(p.status is PageStatus.NO_DATA for p in pages):
        status = BackfillStatus.NO_DATA
    elif plan is not None and plan.covers_all_missing and remaining == 0 and all(
            p.status is PageStatus.STORED for p in pages):
        status = BackfillStatus.COMPLETE
    else:
        status = BackfillStatus.PARTIAL
    return BackfillOutcome(
        status, series, window, plan, tuple(pages), initial, remaining, repaired, deferred,
        sum(r.inserted for r in stored), sum(r.already_stored for r in stored),
        sum(r.conflicts_with_stored for r in stored),
        sum(r.rejected_recorded + r.duplicate_conflicts_recorded for r in stored), history,
        clock_refusal=stop.refusal if stop else None, provider_restriction=stop.restriction if stop else None,
        retry_after_s=stop.retry_after_s if stop else None, error=stop.error if stop else None)

