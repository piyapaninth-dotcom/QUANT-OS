"""Read-only storage facts for freshness reporting (M2-C3b). It RETRIEVES; it never classifies freshness (that is
freshness.py) and never repairs, creates or updates anything.

For each requested series it returns the newest stored candle (the real `candles` table), the `sync_state` row and a
consistency verdict between the two. `sync_state.newest_open_time_ms` is only a high-water mark (D-018), so the two are
compared, never trusted one for the other, and a disagreement is reported as such, never as CONSISTENT.

SNAPSHOT. Everything is read with ONE SQL statement (a row of scalar subqueries). A single statement sees a single
snapshot on PostgreSQL (even at READ COMMITTED) and on SQLite, so an ingestion commit running at the same moment
cannot make the candle and its sync_state row disagree falsely. No lock is taken, nothing is written, and the
PostgreSQL transaction is opened read-only.

COST. One statement and one connection whatever the number of series; each newest-candle lookup is a single probe of
the primary key (exchange, symbol, timeframe, open_time_ms). At most MAX_SERIES series per call.
"""
import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

from sqlalchemy import Engine, func, select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.exc import TimeoutError as PoolTimeout
from sqlalchemy.orm import aliased

from tradeplat.core.timeframes import Timeframe
from tradeplat.db import CandleRow, SyncStateRow, as_utc
from tradeplat.market_data.models import SYMBOL_PATTERN, Exchange

MAX_SERIES = 64
# shortcut: holes older than this many candles are not seen; a stored coverage record is needed for full history
RECENT_WINDOW = 500
type Series = tuple[Exchange, str, Timeframe]


class Consistency(StrEnum):
    CONSISTENT = "CONSISTENT"  # newest candle == sync_state high-water mark
    EMPTY = "EMPTY"  # no candle, and no high-water mark either (a sync row may exist: see sync_row_present)
    MISSING_SYNC_STATE = "MISSING_SYNC_STATE"  # candles exist, no sync_state row
    SYNC_HIGH_WATER_NULL = "SYNC_HIGH_WATER_NULL"  # candles exist, the sync_state row has no high-water mark
    SYNC_AHEAD_OF_CANDLES = "SYNC_AHEAD_OF_CANDLES"  # the mark is newer than any stored candle (or none is stored)
    CANDLES_AHEAD_OF_SYNC = "CANDLES_AHEAD_OF_SYNC"  # a stored candle is newer than the mark


class InvalidSeriesPlan(ValueError):
    """The requested series are malformed, repeated, empty or too many. Nothing was read."""


class FreshnessReadError(RuntimeError):
    """The database could not be read (down, missing schema, timeout). Carries the class name only: a driver message
    can hold SQL, values or connection details."""


@dataclass(frozen=True)
class SeriesStorageFacts:
    series: Series
    latest_candle_open_ms: int | None
    sync_row_present: bool
    sync_newest_open_ms: int | None
    last_success_at: datetime | None  # database time, informational only: NOT a freshness measurement
    consistency: Consistency
    missing_recent: int = 0  # holes among the last RECENT_WINDOW slots up to the newest candle


def validate_series_plan(plan: Sequence[Series]) -> tuple[Series, ...]:
    if isinstance(plan, str | bytes) or not isinstance(plan, Sequence) or not plan:
        raise InvalidSeriesPlan("the plan must be a non-empty sequence of series")
    if len(plan) > MAX_SERIES:
        raise InvalidSeriesPlan(f"at most {MAX_SERIES} series per read")
    out: list[Series] = []
    for item in plan:
        if not (isinstance(item, tuple) and len(item) == 3):
            raise InvalidSeriesPlan("a series is (exchange, symbol, timeframe)")
        exchange, symbol, timeframe = item
        if not isinstance(exchange, Exchange) or not isinstance(timeframe, Timeframe):
            raise InvalidSeriesPlan("a series is (Exchange, symbol, Timeframe)")
        if not isinstance(symbol, str) or not re.fullmatch(SYMBOL_PATTERN, symbol):
            raise InvalidSeriesPlan("invalid symbol")
        out.append((exchange, symbol, timeframe))
    if len(set(out)) != len(out):
        raise InvalidSeriesPlan("the plan contains a duplicate series")
    return tuple(out)


def classify(latest_candle: int | None, row_present: bool, sync_newest: int | None) -> Consistency:
    """Pure: how the newest candle and the sync_state row relate. Never repairs, never guesses."""
    if latest_candle is None:
        return Consistency.EMPTY if sync_newest is None else Consistency.SYNC_AHEAD_OF_CANDLES
    if not row_present:
        return Consistency.MISSING_SYNC_STATE
    if sync_newest is None:
        return Consistency.SYNC_HIGH_WATER_NULL
    if sync_newest == latest_candle:
        return Consistency.CONSISTENT
    return Consistency.SYNC_AHEAD_OF_CANDLES if sync_newest > latest_candle else Consistency.CANDLES_AHEAD_OF_SYNC


def read_storage_facts(engine: Engine, plan: Sequence[Series]) -> tuple[SeriesStorageFacts, ...]:
    """Facts for every series of `plan`, in plan order, from one statement. Raises InvalidSeriesPlan before any
    database access and FreshnessReadError when the database cannot be read."""
    series = validate_series_plan(plan)
    columns = []
    for i, (exchange, symbol, timeframe) in enumerate(series):
        candle_key = (CandleRow.exchange == exchange.value, CandleRow.symbol == symbol,
                      CandleRow.timeframe == timeframe.value)
        sync_key = (SyncStateRow.exchange == exchange.value, SyncStateRow.symbol == symbol,
                    SyncStateRow.timeframe == timeframe.value)
        inner = aliased(CandleRow)  # its own alias, or the newest-candle subquery would correlate to the count
        newest_open = select(func.max(inner.open_time_ms)).where(
            inner.exchange == exchange.value, inner.symbol == symbol, inner.timeframe == timeframe.value
        ).scalar_subquery()
        span = (RECENT_WINDOW - 1) * timeframe.duration_ms
        columns += [
            select(func.min(CandleRow.open_time_ms)).where(*candle_key).scalar_subquery().label(f"first_{i}"),
            select(func.count()).select_from(CandleRow).where(
                *candle_key, CandleRow.open_time_ms >= newest_open - span).scalar_subquery().label(f"recent_{i}"),
            select(func.max(CandleRow.open_time_ms)).where(*candle_key).scalar_subquery().label(f"candle_{i}"),
            select(func.count()).select_from(SyncStateRow).where(*sync_key).scalar_subquery().label(f"rows_{i}"),
            select(SyncStateRow.newest_open_time_ms).where(*sync_key).scalar_subquery().label(f"newest_{i}"),
            select(SyncStateRow.last_success_at).where(*sync_key).scalar_subquery().label(f"success_{i}"),
        ]
    try:
        with engine.connect() as conn:
            if engine.dialect.name == "postgresql":
                conn = conn.execution_options(postgresql_readonly=True)
            row = conn.execute(select(*columns)).one()
    except (DBAPIError, PoolTimeout) as exc:
        raise FreshnessReadError(type(exc).__name__) from None
    facts = []
    for i, s in enumerate(series):
        first, recent, candle, present, newest, success = row[6 * i:6 * i + 6]
        present = bool(present)
        missing = 0
        if candle is not None:  # slots are unique and on the grid, so a shortfall in the count is a hole
            step = s[2].duration_ms
            missing = (candle - max(first, candle - (RECENT_WINDOW - 1) * step)) // step + 1 - recent
        facts.append(SeriesStorageFacts(s, candle, present, newest, as_utc(success) if success else None,
                                        classify(candle, present, newest), missing))
    return tuple(facts)
