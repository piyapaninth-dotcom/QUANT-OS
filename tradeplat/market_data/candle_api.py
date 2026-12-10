"""Read-only candle query foundation for the future /api/v1/candles route (M2-C4a). No route lives here.

It only READS stored candles: no provider, lease, gate, worker or write. Prices go out as exact plain strings
(PlainDecimal), never floats.

PAGINATION is keyset on open_time_ms (the last primary-key column): the cursor `after` is the last returned
open_time_ms and is exclusive. It is NOT a snapshot: a candle backfilled behind the cursor after a page was read is
missed by that walk, and a correction changes a candle's content (see `revision`), never its position or membership.
Consumers needing a reproducible dataset must re-read the whole range.

GAPS are measured only between the first and last candle of ONE page. Nothing here claims the series is complete,
and nothing here says the data is fresh (`fetched_at` is provenance, not exchange time).
"""
import re
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Literal

from pydantic import Field
from sqlalchemy import Engine, select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.exc import TimeoutError as PoolTimeout

from tradeplat.core.timeframes import Timeframe
from tradeplat.db import CandleRow, as_utc
from tradeplat.market_data.models import SYMBOL_PATTERN, Exchange, Frozen, PlainDecimal, UtcDatetime
from tradeplat.market_data.validation import find_gaps

DEFAULT_LIMIT = 500
MAX_LIMIT = 1000
MAX_GAP_DETAILS = 100
MAX_TIME_MS = 253_402_300_799_000  # 9999-12-31: far beyond any real candle, well inside BIGINT
_SYMBOL = re.compile(SYMBOL_PATTERN)


class CandleApiCode(StrEnum):
    INVALID_EXCHANGE = "INVALID_EXCHANGE"
    INVALID_SYMBOL = "INVALID_SYMBOL"
    INVALID_TIMEFRAME = "INVALID_TIMEFRAME"
    MISSING_START = "MISSING_START"
    UNALIGNED_TIME = "UNALIGNED_TIME"
    RANGE_INVERTED = "RANGE_INVERTED"
    LIMIT_OUT_OF_RANGE = "LIMIT_OUT_OF_RANGE"
    INVALID_CURSOR = "INVALID_CURSOR"
    DATABASE_UNAVAILABLE = "DATABASE_UNAVAILABLE"
    READ_INVARIANT_VIOLATED = "READ_INVARIANT_VIOLATED"  # the database answered in a way the reader cannot trust


class CandleApiError(Exception):
    """A client mistake or an unreadable database. `detail` is fixed text: never SQL, a path or a connection string."""

    def __init__(self, code: CandleApiCode, detail: str) -> None:
        super().__init__(f"{code.value}: {detail}")
        self.code, self.detail = code, detail


@dataclass(frozen=True)
class CandleQuery:
    exchange: Exchange
    symbol: str
    timeframe: Timeframe
    start_ms: int
    end_ms: int | None = None
    limit: int = DEFAULT_LIMIT
    after: int | None = None


def _int(value: Any, code: CandleApiCode, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise CandleApiError(code, f"{name} must be an integer")
    if not 0 <= value <= MAX_TIME_MS and name != "limit":
        raise CandleApiError(code, f"{name} is out of range")
    return value


def parse_query(*, exchange: Any, symbol: Any, timeframe: Any, start_ms: Any = None, end_ms: Any = None,
                limit: Any = DEFAULT_LIMIT, after: Any = None) -> CandleQuery:
    """Validate raw values before any database access. Raises CandleApiError."""
    try:
        ex = Exchange(exchange)
    except ValueError:
        raise CandleApiError(CandleApiCode.INVALID_EXCHANGE, "unsupported exchange") from None
    if not isinstance(symbol, str) or not _SYMBOL.fullmatch(symbol):
        raise CandleApiError(CandleApiCode.INVALID_SYMBOL, "symbol must be 2-20 characters of A-Z and 0-9")
    try:
        tf = Timeframe(timeframe)
    except ValueError:
        raise CandleApiError(CandleApiCode.INVALID_TIMEFRAME, "unsupported timeframe") from None
    if start_ms is None:
        raise CandleApiError(CandleApiCode.MISSING_START, "start_ms is required")
    start = _int(start_ms, CandleApiCode.UNALIGNED_TIME, "start_ms")
    end = None if end_ms is None else _int(end_ms, CandleApiCode.UNALIGNED_TIME, "end_ms")
    cursor = None if after is None else _int(after, CandleApiCode.INVALID_CURSOR, "after")
    for name, value in (("start_ms", start), ("end_ms", end)):
        if value is not None and not tf.is_aligned(value):
            raise CandleApiError(CandleApiCode.UNALIGNED_TIME, f"{name} is not on the {tf.value} time grid")
    if end is not None and end < start:
        raise CandleApiError(CandleApiCode.RANGE_INVERTED, "end_ms must not be before start_ms")
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX_LIMIT:
        raise CandleApiError(CandleApiCode.LIMIT_OUT_OF_RANGE, f"limit must be an integer from 1 to {MAX_LIMIT}")
    if cursor is not None and (not tf.is_aligned(cursor) or cursor < start or (end is not None and cursor > end)):
        raise CandleApiError(CandleApiCode.INVALID_CURSOR, "after must be an aligned time inside the range")
    return CandleQuery(ex, symbol, tf, start, end, limit, cursor)


class CandleView(Frozen):
    open_time_ms: int
    open: PlainDecimal
    high: PlainDecimal
    low: PlainDecimal
    close: PlainDecimal
    volume: PlainDecimal
    quote_volume: PlainDecimal | None
    trade_count: int | None
    provider_close_time_ms: int | None
    source: str
    fetched_at: UtcDatetime  # provenance only: not exchange time
    revision: int
    corrected: bool  # revision > 1


class GapView(Frozen):
    first_open_ms: int
    last_open_ms: int
    count: int


class GapsWithinPage(Frozen):
    scope: Literal["first-to-last candle of this page only"] = "first-to-last candle of this page only"
    missing_slots: int  # exact, even when `gaps` is capped
    gaps: tuple[GapView, ...]
    truncated: bool


class CandlePage(Frozen):
    exchange: Exchange
    symbol: str
    timeframe: Timeframe
    start_ms: int
    end_ms: int | None
    candles: tuple[CandleView, ...]
    count: int
    has_more: bool
    next_after_open_time_ms: int | None
    gaps_within_page: GapsWithinPage
    completeness: dict[str, Any] = Field(default_factory=lambda: {
        "checked": False, "note": "a page proves nothing about gaps outside it or about the whole range"})
    freshness: dict[str, Any] = Field(default_factory=lambda: {"evaluated": False})


def _view(r: Any) -> CandleView:
    return CandleView(
        open_time_ms=r.open_time_ms, open=r.open, high=r.high, low=r.low, close=r.close, volume=r.volume,
        quote_volume=r.quote_volume, trade_count=r.trade_count, provider_close_time_ms=r.provider_close_time_ms,
        source=r.source, fetched_at=as_utc(r.fetched_at), revision=r.revision, corrected=r.revision > 1)


def _gaps(candles: tuple[CandleView, ...], tf: Timeframe) -> GapsWithinPage:
    if len(candles) < 2:
        return GapsWithinPage(missing_slots=0, gaps=(), truncated=False)
    found = find_gaps([c.open_time_ms for c in candles], tf, candles[0].open_time_ms, candles[-1].open_time_ms)
    return GapsWithinPage(missing_slots=sum(g.count for g in found),
                          gaps=tuple(GapView(first_open_ms=g.first_open_ms, last_open_ms=g.last_open_ms,
                                             count=g.count) for g in found[:MAX_GAP_DETAILS]),
                          truncated=len(found) > MAX_GAP_DETAILS)


def read_candle_page(engine: Engine, q: CandleQuery) -> CandlePage:
    """One indexed primary-key range read of at most limit + 1 rows (the extra row only says whether more exist)."""
    stmt = select(CandleRow).where(
        CandleRow.exchange == q.exchange.value, CandleRow.symbol == q.symbol,
        CandleRow.timeframe == q.timeframe.value, CandleRow.open_time_ms >= q.start_ms)
    if q.after is not None:
        stmt = stmt.where(CandleRow.open_time_ms > q.after)
    if q.end_ms is not None:
        stmt = stmt.where(CandleRow.open_time_ms <= q.end_ms)
    stmt = stmt.order_by(CandleRow.open_time_ms).limit(q.limit + 1)
    try:
        with engine.connect() as conn:
            if engine.dialect.name == "postgresql":
                conn = conn.execution_options(postgresql_readonly=True)
            rows = conn.execute(stmt).all()
    except (DBAPIError, PoolTimeout) as exc:
        raise CandleApiError(CandleApiCode.DATABASE_UNAVAILABLE, "the database could not be read") from exc
    more = len(rows) > q.limit
    candles = tuple(_view(r) for r in rows[:q.limit])
    return CandlePage(
        exchange=q.exchange, symbol=q.symbol, timeframe=q.timeframe, start_ms=q.start_ms, end_ms=q.end_ms,
        candles=candles, count=len(candles), has_more=more,
        next_after_open_time_ms=candles[-1].open_time_ms if more else None,
        gaps_within_page=_gaps(candles, q.timeframe))
