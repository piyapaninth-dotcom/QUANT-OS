"""ONE bounded, OFFLINE ingestion cycle for BINANCE BTCUSDT 1m (D-019). Not a worker: nothing here repeats or runs it.

OFFLINE USE ONLY. The caller gives a plain synchronous function (`def` or `lambda`) that answers HTTP requests, and
this module builds the transport itself, over `httpx.MockTransport`. Bound methods, callable objects, clients,
transports and adapters are refused, so a real one cannot be passed in by accident. The reply function is TRUSTED test
code: the check is not a sandbox, and a function written to use the network will reach it. Live ingestion is not
authorized, and needs `provider_state` (persisted bans and wait times) first.

CLOCK. Candles are judged against one fixed time chosen BEFORE the fetch:
`min(first.effective_ms, ceiling - MAX_ROUND_TRIP_MS // 2)`, where `ceiling` is the exchange time at the moment of the
measurement. A local clock that jumps forward afterwards cannot move it. That the exchange's own clock is right, and
that its candles are final within the settle margin, are assumptions.

LEASE. The caller acquires and releases. The cycle renews before each slow step and never acquires.

FAILURES are counted in `sync_state` at most once per cycle. `LeaseLost`, `CommitOutcomeUnknown` and programming
errors are raised to the caller and not recorded here.
"""
import inspect
import logging
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum

import httpx
from sqlalchemy import Engine
from sqlalchemy.exc import DBAPIError
from sqlalchemy.exc import TimeoutError as PoolTimeout

from tradeplat.core.timeframes import Timeframe
from tradeplat.market_data.closure import (
    MAX_ROUND_TRIP_MS,
    ClockMeasurementRejected,
    exchange_now_ms,
    latest_closed_open_ms,
)
from tradeplat.market_data.lease import Lease, record_sync_failure_fenced, renew, store_batch_fenced
from tradeplat.market_data.models import Candle, Exchange
from tradeplat.market_data.providers.base import ProviderError
from tradeplat.market_data.providers.binance.adapter import BinanceSpotAdapter, make_transport
from tradeplat.market_data.repository import Series, StoreResult, sync_error_text
from tradeplat.market_data.trusted_clock import ClockRefusal, TrustedNow, trusted_now
from tradeplat.market_data.validation import find_gaps, normalize_batch

log = logging.getLogger(__name__)

Replies = Callable[[httpx.Request], httpx.Response]

SERIES: Series = (Exchange.BINANCE, "BTCUSDT", Timeframe.M1)
WINDOW_SLOTS = 1_440  # 24 hours of one-minute candles
# The database refused or was unreachable. Other SQLAlchemy errors are mistakes in our code and are raised.
DATABASE_ERRORS = (DBAPIError, PoolTimeout)


class CycleStatus(StrEnum):
    STORED = "STORED"
    STORED_WITH_MISSING = "STORED_WITH_MISSING"  # stored, but some slots of the window had no acceptable candle
    NO_USABLE_CANDLE = "NO_USABLE_CANDLE"  # only conflicts and rejections: recorded, counted as a failure
    NO_DATA = "NO_DATA"  # nothing came back for slots that are already closed
    CLOCK_REFUSED = "CLOCK_REFUSED"
    PROVIDER_FAILED = "PROVIDER_FAILED"
    INCOMPLETE_FETCH = "INCOMPLETE_FETCH"
    DATABASE_FAILED = "DATABASE_FAILED"


@dataclass(frozen=True)
class CycleOutcome:
    status: CycleStatus
    # The last clock result that was ACCEPTED, possibly in an earlier cycle. Pass it back as `previous` and nothing
    # else: it is history, never the current time, even when `status` is CLOCK_REFUSED.
    clock_history: TrustedNow | None
    clock_refusal: ClockRefusal | None = None
    clock_suspicious: bool = False
    window: tuple[int, int] | None = None  # first and last candle open time requested, both inclusive
    stored: StoreResult | None = None
    missing_slots: int | None = None
    failure_recorded: bool = False  # a failure of this cycle is counted in sync_state: do not record it again
    error: str | None = None  # class name (and endpoint path) only, never a message
    record_error: str | None = None  # why the failure could not be counted
    retry_after_s: float | None = None


class ClockUntrusted(Exception):
    pass


class IncompleteFetch(Exception):
    pass


class NoData(Exception):
    pass


class _Failed(Exception):
    def __init__(self, status: CycleStatus, error: Exception, refusal: ClockRefusal | None = None) -> None:
        super().__init__(status)
        self.status, self.error, self.refusal = status, error, refusal


@dataclass
class _Progress:
    history: TrustedNow | None
    suspicious: bool = False
    window: tuple[int, int] | None = None


def run_ingestion_cycle(
    engine: Engine,
    lease: Lease,
    replies: Replies,
    *,
    local_ms: Callable[[], int],
    previous: TrustedNow | None = None,
) -> CycleOutcome:
    """Fetch and store the last 1,440 closed candles once. `local_ms` is the local clock in UTC milliseconds."""
    if not inspect.isfunction(replies) or inspect.iscoroutinefunction(replies):  # a bound `client.send` is callable too
        raise TypeError("replies must be a plain synchronous function from httpx.Request to httpx.Response")
    progress = _Progress(previous)
    refusal: ClockRefusal | None = None
    error: Exception
    try:
        with make_transport(http_transport=httpx.MockTransport(replies), sleep=lambda _seconds: None) as http:
            return _collect(engine, lease, BinanceSpotAdapter(http, local_ms=local_ms), local_ms, progress)
    except _Failed as failed:
        status, error, refusal = failed.status, failed.error, failed.refusal
    except ClockMeasurementRejected as exc:
        status, error = CycleStatus.CLOCK_REFUSED, exc
    except ProviderError as exc:
        status, error = CycleStatus.PROVIDER_FAILED, exc
    except DATABASE_ERRORS as exc:  # known to be rolled back: an uncertain commit is CommitOutcomeUnknown instead
        status, error = CycleStatus.DATABASE_FAILED, exc
    # The one place a failure is recorded, outside every `try` above, so it cannot happen twice.
    text = sync_error_text(error)
    log.warning("ingestion cycle failed: %s (%s)", status.value, text)
    record_error = None
    try:
        record_sync_failure_fenced(engine, lease, SERIES, error)  # LeaseLost and CommitOutcomeUnknown propagate
    except DATABASE_ERRORS as exc:
        record_error = sync_error_text(exc)
        log.error("the failure could not be recorded (%s)", record_error)
    return CycleOutcome(
        status, progress.history, refusal, progress.suspicious, progress.window,
        failure_recorded=record_error is None, error=text, record_error=record_error,
        retry_after_s=getattr(error, "retry_after_s", None))


def _clock_refused(refusal: ClockRefusal) -> _Failed:
    return _Failed(CycleStatus.CLOCK_REFUSED, ClockUntrusted(), refusal)


def _collect(
    engine: Engine, lease: Lease, adapter: BinanceSpotAdapter, local_ms: Callable[[], int], progress: _Progress
) -> CycleOutcome:
    renew(engine, lease)
    offset = adapter.server_time()
    first = trusted_now(local_ms(), offset, progress.history)
    if isinstance(first, ClockRefusal):
        raise _clock_refused(first)
    progress.history, progress.suspicious = first, first.suspicious
    if first.suspicious:
        log.warning("local and exchange clocks differ by %d ms", offset.offset_ms)

    ceiling = exchange_now_ms(offset.measured_at_ms, offset)
    if ceiling is None:  # never fall back to `first.effective_ms`
        raise _clock_refused(ClockRefusal.OFFSET_NOT_TRUSTED)
    safe_now = min(first.effective_ms, ceiling - MAX_ROUND_TRIP_MS // 2)
    timeframe = SERIES[2]
    end = latest_closed_open_ms(timeframe, safe_now)
    if end is None or end < (WINDOW_SLOTS - 1) * timeframe.duration_ms:
        raise _clock_refused(ClockRefusal.OFFSET_NOT_TRUSTED)  # a clock near 1970 is not a clock
    start = end - (WINDOW_SLOTS - 1) * timeframe.duration_ms
    progress.window = (start, end)

    candles = _fetch(engine, lease, adapter, start, end)

    second = trusted_now(local_ms(), offset, first)
    if isinstance(second, ClockRefusal):
        raise _clock_refused(second)
    progress.history = second

    batch = normalize_batch(candles, safe_now)
    if not (batch.accepted or batch.rejected or batch.conflicts):
        raise _Failed(CycleStatus.NO_DATA, NoData())  # the writer would call an empty batch healthy
    renew(engine, lease)
    result = store_batch_fenced(engine, lease, batch, series=SERIES)

    gaps = find_gaps((c.open_time_ms for c in batch.accepted), timeframe, start, end)
    missing = sum(g.count for g in gaps)
    if result.no_usable_candle:
        status = CycleStatus.NO_USABLE_CANDLE  # the writer already counted this failure
    else:
        status = CycleStatus.STORED_WITH_MISSING if missing else CycleStatus.STORED
    return CycleOutcome(
        status, second, clock_suspicious=progress.suspicious, window=progress.window, stored=result,
        missing_slots=missing, failure_recorded=result.no_usable_candle)


def _fetch(engine: Engine, lease: Lease, adapter: BinanceSpotAdapter, start: int, end: int) -> list[Candle]:
    """At most two pages, all or nothing. No transaction is open while a request is made."""
    _, symbol, timeframe = SERIES
    renew(engine, lease)
    page = adapter.candles(symbol, timeframe, start_ms=start, end_ms=end, max_pages=1, max_candles=WINDOW_SLOTS)
    candles = list(page.candles)
    if not page.truncated:
        return candles
    cursor = page.next_start_ms
    # Open times are not grid-checked by the parser, and the adapter would raise a bare ValueError for such a cursor.
    if cursor is None or not (start < cursor <= end and timeframe.is_aligned(cursor)):
        raise _Failed(CycleStatus.INCOMPLETE_FETCH, IncompleteFetch())
    renew(engine, lease)
    page = adapter.candles(
        symbol, timeframe, start_ms=cursor, end_ms=end, max_pages=1, max_candles=WINDOW_SLOTS - len(candles))
    if page.truncated:
        raise _Failed(CycleStatus.INCOMPLETE_FETCH, IncompleteFetch())
    return candles + list(page.candles)
