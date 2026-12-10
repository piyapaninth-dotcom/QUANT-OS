"""A bounded, OFFLINE ingestion pass over an explicit plan of series (M2-C1). Not a worker: nothing here repeats it.

The plan is a fixed, validated list of (BINANCE, symbol, timeframe) series; symbols come from an allowlist and are never
discovered. One call handles at most `max_series` series, taken in plan order from `start_index` (wrapping round), so a
16-series plan is worked through in deterministic batches and never in one unbounded pass. Each series is one request
for the newest `WINDOW_SLOTS` closed candles. `PlanOutcome.next_index` says where the next call should start.

Everything the single-series cycle of D-019 (unchanged) guarantees still holds, and the same
offline rule applies: the caller gives a plain synchronous reply function and the transport is built here over
`httpx.MockTransport`, so no real network is reachable.

CLOCK. One exchange-time measurement per call fixes the instant candles are judged against (as in D-019); the local
clock is re-checked after every fetch and a refusal stores nothing for that series and stops the pass.

LEASE. The caller acquires and releases. The lease is renewed before every request and before every write; no
database transaction is open while a request is made. `LeaseLost` and `CommitOutcomeUnknown` are raised to the caller
at once (the series stored so far are durable; `sync_state` shows them). The report is lost in that case.

FAILURES. A series failing on its own account (bad reply, empty reply, no usable candle) is counted in `sync_state`
once and the pass goes on. A rate limit, ban, geo restriction, unavailable gate, untrusted clock or database failure
stops the pass: the remaining series are reported as not attempted, never skipped silently. A pass with any failed or
unattempted series is never reported COMPLETE.
"""
import inspect
import logging
from collections.abc import Callable, Sequence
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
    ClockOffset,
    exchange_now_ms,
    latest_closed_open_ms,
)
from tradeplat.market_data.lease import Lease, record_sync_failure_fenced, renew, store_batch_fenced
from tradeplat.market_data.models import Candle, Exchange
from tradeplat.market_data.providers.base import (
    GeoRestricted,
    ProviderBanned,
    ProviderError,
    ProviderGateUnavailable,
    RateLimited,
)
from tradeplat.market_data.providers.binance.adapter import BinanceSpotAdapter, make_transport
from tradeplat.market_data.repository import Series, StoreResult, sync_error_text
from tradeplat.market_data.trusted_clock import ClockRefusal, TrustedNow, trusted_now
from tradeplat.market_data.validation import Gap, find_gaps, normalize_batch

log = logging.getLogger(__name__)

Replies = Callable[[httpx.Request], httpx.Response]

# The database refused or was unreachable. Other SQLAlchemy errors are mistakes in our code and are raised.
DATABASE_ERRORS = (DBAPIError, PoolTimeout)


class IncompleteFetch(Exception):
    """A page that should have covered the whole window did not."""


class NoData(Exception):
    """Nothing came back for slots that are already closed."""

ALLOWED_SYMBOLS = ("BTCUSDT", "ETHUSDT")
WINDOW_SLOTS = 1_000  # the exchange's page maximum: one request per series
DEFAULT_MAX_SERIES = 4
# Deterministic order: symbol, then the shortest timeframe first.
_BY_LENGTH = sorted(Timeframe, key=lambda t: t.duration_ms)
DEFAULT_PLAN: tuple[Series, ...] = tuple((Exchange.BINANCE, sym, tf) for sym in ALLOWED_SYMBOLS for tf in _BY_LENGTH)


class InvalidPlan(ValueError):
    """The plan is empty, has a duplicate or an unknown series, or the batch size or start index is unusable."""


def validate_plan(plan: Sequence[Series]) -> tuple[Series, ...]:
    if isinstance(plan, str | bytes) or not isinstance(plan, Sequence) or not plan:
        raise InvalidPlan("the plan must be a non-empty sequence of series")
    out: list[Series] = []
    for item in plan:
        if not (isinstance(item, tuple) and len(item) == 3):
            raise InvalidPlan("a series is (exchange, symbol, timeframe)")
        exchange, symbol, timeframe = item
        if exchange is not Exchange.BINANCE:
            raise InvalidPlan(f"unsupported exchange {exchange!r}")
        if symbol not in ALLOWED_SYMBOLS:
            raise InvalidPlan(f"symbol {symbol!r} is not in the allowlist {ALLOWED_SYMBOLS}")
        if not isinstance(timeframe, Timeframe):
            raise InvalidPlan(f"{timeframe!r} is not a supported timeframe")
        out.append((exchange, symbol, timeframe))
    if len(set(out)) != len(out):
        raise InvalidPlan("the plan contains a duplicate series")
    return tuple(out)


class SeriesStatus(StrEnum):
    STORED = "STORED"
    STORED_WITH_MISSING = "STORED_WITH_MISSING"  # stored, but some slots of the window had no acceptable candle
    NO_USABLE_CANDLE = "NO_USABLE_CANDLE"  # only conflicts and rejections: recorded, counted as a failure
    NO_DATA = "NO_DATA"  # nothing came back for slots that are already closed
    INCOMPLETE_FETCH = "INCOMPLETE_FETCH"
    PROVIDER_FAILED = "PROVIDER_FAILED"
    CLOCK_REFUSED = "CLOCK_REFUSED"
    DATABASE_FAILED = "DATABASE_FAILED"
    NOT_ATTEMPTED = "NOT_ATTEMPTED"


COMPLETED = (SeriesStatus.STORED, SeriesStatus.STORED_WITH_MISSING)


class PlanStatus(StrEnum):
    COMPLETE = "COMPLETE"  # every series of this batch stored
    PARTIAL = "PARTIAL"  # some series failed or were not attempted
    CLOCK_REFUSED = "CLOCK_REFUSED"
    PROVIDER_RESTRICTED = "PROVIDER_RESTRICTED"
    DATABASE_FAILED = "DATABASE_FAILED"


@dataclass(frozen=True)
class SeriesReport:
    series: Series
    status: SeriesStatus
    window: tuple[int, int] | None = None
    stored: StoreResult | None = None
    missing_slots: int | None = None
    gaps: tuple[Gap, ...] = ()
    failure_recorded: bool = False
    error: str | None = None  # class name (and endpoint path) only, never a message


@dataclass(frozen=True)
class PlanOutcome:
    status: PlanStatus
    configured: tuple[Series, ...]  # the whole plan
    batch: tuple[Series, ...]  # what this call was asked to do, in order
    reports: tuple[SeriesReport, ...]  # one per batch series, NOT_ATTEMPTED ones included
    next_index: int  # where the next call should start (wraps round the plan)
    clock_history: TrustedNow | None
    clock_refusal: ClockRefusal | None = None
    clock_suspicious: bool = False
    provider_restriction: str | None = None  # RATE_LIMITED, BANNED, GEO_RESTRICTED or GATE_UNAVAILABLE
    retry_after_s: float | None = None
    error: str | None = None

    @property
    def completed(self) -> tuple[Series, ...]:
        return tuple(r.series for r in self.reports if r.status in COMPLETED)

    @property
    def failed(self) -> tuple[SeriesReport, ...]:
        skip = (*COMPLETED, SeriesStatus.NOT_ATTEMPTED)
        return tuple(r for r in self.reports if r.status not in skip)

    @property
    def not_attempted(self) -> tuple[Series, ...]:
        return tuple(r.series for r in self.reports if r.status is SeriesStatus.NOT_ATTEMPTED)

    @property
    def attempted(self) -> tuple[Series, ...]:
        return tuple(r.series for r in self.reports if r.status is not SeriesStatus.NOT_ATTEMPTED)


class _Stop(Exception):
    """Ends the pass: carries what is known about why and the report of the series it happened on, if any."""

    def __init__(self, status: PlanStatus, report: SeriesReport | None, *, restriction: str | None = None,
                 retry_after_s: float | None = None, refusal: ClockRefusal | None = None,
                 error: str | None = None) -> None:
        super().__init__(status.value)
        self.status, self.report, self.restriction = status, report, restriction
        self.retry_after_s, self.refusal, self.error = retry_after_s, refusal, error


@dataclass
class _Pass:
    engine: Engine
    lease: Lease
    adapter: BinanceSpotAdapter
    local_ms: Callable[[], int]
    offset: ClockOffset
    safe_now: int
    history: TrustedNow
    suspicious: bool


def run_ingestion_plan(
    engine: Engine,
    lease: Lease,
    replies: Replies,
    plan: Sequence[Series] = DEFAULT_PLAN,
    *,
    local_ms: Callable[[], int],
    previous: TrustedNow | None = None,
    start_index: int = 0,
    max_series: int = DEFAULT_MAX_SERIES,
) -> PlanOutcome:
    """Fetch and store the newest `WINDOW_SLOTS` closed candles of up to `max_series` series, once each."""
    if not inspect.isfunction(replies) or inspect.iscoroutinefunction(replies):  # a bound `client.send` is callable too
        raise TypeError("replies must be a plain synchronous function from httpx.Request to httpx.Response")
    configured = validate_plan(plan)
    n = len(configured)
    if isinstance(start_index, bool) or not isinstance(start_index, int) or not 0 <= start_index < n:
        raise InvalidPlan(f"start_index must be an integer in 0..{n - 1}")
    if isinstance(max_series, bool) or not isinstance(max_series, int) or max_series < 1:
        raise InvalidPlan("max_series must be a positive integer")
    batch = tuple(configured[(start_index + i) % n] for i in range(min(max_series, n)))
    done: list[SeriesReport] = []
    state: _Pass | None = None
    stop: _Stop | None = None
    try:
        with make_transport(http_transport=httpx.MockTransport(replies), sleep=lambda _seconds: None) as http:
            adapter = BinanceSpotAdapter(http, local_ms=local_ms)
            state = _begin(engine, lease, adapter, local_ms, previous)
            for series in batch:
                done.append(_one_series(state, series))
    except _Stop as exc:
        stop = exc
    except ClockMeasurementRejected as exc:
        stop = _Stop(PlanStatus.CLOCK_REFUSED, None, refusal=ClockRefusal.OFFSET_NOT_TRUSTED, error=type(exc).__name__)
    except ProviderError as exc:  # the server-time request itself failed: nothing was attempted
        stop = _provider_stop(exc, None)
    except DATABASE_ERRORS as exc:  # the first renewal failed: nothing was attempted
        stop = _Stop(PlanStatus.DATABASE_FAILED, None, error=sync_error_text(exc))
    return _outcome(configured, batch, done, stop, start_index, state, previous)


def _begin(engine: Engine, lease: Lease, adapter: BinanceSpotAdapter, local_ms: Callable[[], int],
           previous: TrustedNow | None) -> _Pass:
    renew(engine, lease)
    offset = adapter.server_time()
    first = trusted_now(local_ms(), offset, previous)
    if isinstance(first, ClockRefusal):
        raise _Stop(PlanStatus.CLOCK_REFUSED, None, refusal=first)
    ceiling = exchange_now_ms(offset.measured_at_ms, offset)
    if ceiling is None:  # never fall back to `first.effective_ms`
        raise _Stop(PlanStatus.CLOCK_REFUSED, None, refusal=ClockRefusal.OFFSET_NOT_TRUSTED)
    if first.suspicious:
        log.warning("local and exchange clocks differ by %d ms", offset.offset_ms)
    safe_now = min(first.effective_ms, ceiling - MAX_ROUND_TRIP_MS // 2)
    return _Pass(engine, lease, adapter, local_ms, offset, safe_now, first, first.suspicious)


def _record(p: _Pass, series: Series, error: BaseException) -> bool:
    """Count the failure once; False when it could not be written (LeaseLost and CommitOutcomeUnknown propagate)."""
    try:
        record_sync_failure_fenced(p.engine, p.lease, series, error)
    except DATABASE_ERRORS as exc:
        log.error("the failure could not be recorded (%s)", sync_error_text(exc))
        return False
    return True


def _provider_stop(exc: ProviderError, report: SeriesReport | None) -> _Stop:
    if isinstance(exc, RateLimited):
        return _Stop(PlanStatus.PROVIDER_RESTRICTED, report, restriction="RATE_LIMITED",
                     retry_after_s=exc.retry_after_s)
    if isinstance(exc, ProviderBanned):
        return _Stop(PlanStatus.PROVIDER_RESTRICTED, report, restriction="BANNED", retry_after_s=exc.retry_after_s)
    if isinstance(exc, GeoRestricted):
        return _Stop(PlanStatus.PROVIDER_RESTRICTED, report, restriction="GEO_RESTRICTED")
    if isinstance(exc, ProviderGateUnavailable):
        return _Stop(PlanStatus.PROVIDER_RESTRICTED, report, restriction="GATE_UNAVAILABLE")
    return _Stop(PlanStatus.PARTIAL, report, error=sync_error_text(exc))  # not a restriction: nothing was attempted


STOPPING_PROVIDER_ERRORS = (RateLimited, ProviderBanned, GeoRestricted, ProviderGateUnavailable)


def _failed(p: _Pass, series: Series, status: SeriesStatus, window: tuple[int, int], error: Exception) -> SeriesReport:
    recorded = _record(p, series, error)
    return SeriesReport(series, status, window=window, failure_recorded=recorded, error=sync_error_text(error))


def _one_series(p: _Pass, series: Series) -> SeriesReport:
    _, symbol, timeframe = series
    end = latest_closed_open_ms(timeframe, p.safe_now)
    if end is None or end < (WINDOW_SLOTS - 1) * timeframe.duration_ms:  # a clock near 1970 is not a clock
        report = SeriesReport(series, SeriesStatus.CLOCK_REFUSED)
        raise _Stop(PlanStatus.CLOCK_REFUSED, report, refusal=ClockRefusal.OFFSET_NOT_TRUSTED)
    window = (end - (WINDOW_SLOTS - 1) * timeframe.duration_ms, end)
    try:
        renew(p.engine, p.lease)
        page = p.adapter.candles(symbol, timeframe, start_ms=window[0], end_ms=window[1], max_pages=1,
                                 max_candles=WINDOW_SLOTS)
        if page.truncated:  # one page covers the window, so a truncated reply cannot be trusted as complete
            return _failed(p, series, SeriesStatus.INCOMPLETE_FETCH, window, IncompleteFetch())
        candles: list[Candle] = list(page.candles)

        second = trusted_now(p.local_ms(), p.offset, p.history)
        if isinstance(second, ClockRefusal):
            raise _Stop(PlanStatus.CLOCK_REFUSED, SeriesReport(series, SeriesStatus.CLOCK_REFUSED, window=window),
                        refusal=second)
        p.history, p.suspicious = second, p.suspicious or second.suspicious

        batch = normalize_batch(candles, p.safe_now)
        if not (batch.accepted or batch.rejected or batch.conflicts):
            return _failed(p, series, SeriesStatus.NO_DATA, window, NoData())  # the writer would call it healthy
        renew(p.engine, p.lease)
        result = store_batch_fenced(p.engine, p.lease, batch, series=series)
    except STOPPING_PROVIDER_ERRORS as exc:
        report = _failed(p, series, SeriesStatus.PROVIDER_FAILED, window, exc)
        raise _provider_stop(exc, report) from exc
    except ProviderError as exc:  # this series only: count it and go on
        return _failed(p, series, SeriesStatus.PROVIDER_FAILED, window, exc)
    except DATABASE_ERRORS as exc:  # known rolled back (an uncertain commit is CommitOutcomeUnknown, raised)
        report = _failed(p, series, SeriesStatus.DATABASE_FAILED, window, exc)
        raise _Stop(PlanStatus.DATABASE_FAILED, report, error=report.error) from exc
    gaps = find_gaps((c.open_time_ms for c in batch.accepted), timeframe, window[0], window[1])
    missing = sum(g.count for g in gaps)
    if result.no_usable_candle:
        return SeriesReport(series, SeriesStatus.NO_USABLE_CANDLE, window=window, stored=result, missing_slots=missing,
                            gaps=gaps, failure_recorded=True)  # the writer already counted this failure
    status = SeriesStatus.STORED_WITH_MISSING if missing else SeriesStatus.STORED
    return SeriesReport(series, status, window=window, stored=result, missing_slots=missing, gaps=gaps)


def _outcome(configured: tuple[Series, ...], batch: tuple[Series, ...], done: list[SeriesReport],
             stop: _Stop | None, start_index: int, state: _Pass | None, previous: TrustedNow | None) -> PlanOutcome:
    n = len(configured)
    reports = list(done)
    if stop is not None and stop.report is not None:
        reports.append(stop.report)
    seen = {r.series for r in reports}
    reports += [SeriesReport(s, SeriesStatus.NOT_ATTEMPTED) for s in batch if s not in seen]
    # A stopped series is retried first next time; one that failed on its own account is passed over.
    advanced = len(done)
    history = state.history if state is not None else previous
    if stop is None:
        ok = all(r.status in COMPLETED for r in reports)
        return PlanOutcome(PlanStatus.COMPLETE if ok else PlanStatus.PARTIAL, configured, batch, tuple(reports),
                           (start_index + advanced) % n, history, clock_suspicious=bool(state and state.suspicious))
    return PlanOutcome(
        stop.status, configured, batch, tuple(reports), (start_index + advanced) % n, history,
        clock_refusal=stop.refusal, clock_suspicious=bool(state and state.suspicious),
        provider_restriction=stop.restriction, retry_after_s=stop.retry_after_s, error=stop.error)
