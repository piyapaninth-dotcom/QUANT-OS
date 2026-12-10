"""Read-only market discovery for the future /api/v1/markets route (M2-C4c). No route lives here.

A market is listed ONLY if a candle or a sync_state row is stored for it. Nothing comes from the ingestion plan, the
health series, a hard-coded list, an exchange or CoinGecko. A market_symbols or tickers row alone never creates a
market. Each listed market carries its STORED exchange rules and 24h ticker (M2-C5b writers), or `null` when none is
stored: never guessed, never zero. The ticker is a stored snapshot: freshness is NOT_EVALUATED here (fetched_at is our
clock and proves nothing about the exchange), and bid/ask are informational top-of-book values, not executable quotes.
Rules say nothing about the exchange's CURRENT status and approve no order: the risk engine owns that.

CONSISTENCY. On PostgreSQL the whole page (discovery, timeframes, rules, tickers) is read in ONE read-only
REPEATABLE READ transaction, so metadata cannot come from a later state than the discovered markets. SQLite (test
stand-in only) gives no such guarantee. Rules and tickers cost two extra statements per page, never one per market.

QUERY SHAPE. Finding the distinct (exchange, symbol) pairs of the candles table with DISTINCT would scan the whole
candle history. Instead each pair is found by one primary-key seek ("the first pair after this one", a loose index
scan), so a page costs about one seek per market, never a pass over the candles. Per market there is then one
statement of eight primary-key probes (one per timeframe). Everything is a SELECT in one read-only connection.

PAGINATION is keyset on (exchange, symbol); the cursor is "exchange:SYMBOL" and exclusive. Pages are not a snapshot:
a market stored after a page was read is only seen by a walk that has not passed its key yet.

ORDERING CONTRACT. Pairs from the two tables are merged in Python order, so the database must order them the same
way: byte order. Exchanges are lowercase letters and symbols are [A-Z0-9], which most collations order bytewise, but
that is not assumed: on PostgreSQL a tiny literal probe is ordered by the database once per engine and compared with
Python's order; a mismatch fails closed (READ_INVARIANT_VIOLATED, HTTP 503) instead of returning a
wrongly ordered or looping page. SQLite compares bytes by default.

PROGRESS. Every candle-key seek must return a key strictly greater than the previous one, and at most limit + 1 seeks
are made. A seek that does not advance stops the read with READ_INVARIANT_VIOLATED; no partial page is returned.
"""
import re
from dataclasses import dataclass
from typing import Any, Literal
from weakref import WeakSet

from pydantic import Field
from sqlalchemy import ColumnElement, Connection, Engine, Select, String, func, literal, select, tuple_, union_all
from sqlalchemy.exc import DBAPIError
from sqlalchemy.exc import TimeoutError as PoolTimeout
from sqlalchemy.orm import InstrumentedAttribute

from tradeplat.core.timeframes import Timeframe
from tradeplat.db import CandleRow, MarketSymbolRow, SyncStateRow, TickerRow, as_utc
from tradeplat.market_data.candle_api import CandleApiCode, CandleApiError
from tradeplat.market_data.models import SYMBOL_PATTERN, Exchange, Frozen, PlainDecimal, UtcDatetime

DEFAULT_LIMIT = 100
MAX_LIMIT = 200
_CURSOR = re.compile(rf"([a-z]+):({SYMBOL_PATTERN[1:-1]})")

Key = tuple[str, str]


@dataclass(frozen=True)
class MarketsQuery:
    limit: int = DEFAULT_LIMIT
    after: Key | None = None


def parse_markets_query(*, limit: object = None, after: object = None) -> MarketsQuery:
    """Validate raw values before any database access (limit None = the default). Raises CandleApiError."""
    if limit is None:
        limit = DEFAULT_LIMIT
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX_LIMIT:
        raise CandleApiError(CandleApiCode.LIMIT_OUT_OF_RANGE, f"limit must be an integer from 1 to {MAX_LIMIT}")
    if after is None:
        return MarketsQuery(limit)
    m = _CURSOR.fullmatch(after) if isinstance(after, str) else None
    if m is None or m.group(1) not in {e.value for e in Exchange}:
        raise CandleApiError(CandleApiCode.INVALID_CURSOR, "after must look like exchange:SYMBOL")
    return MarketsQuery(limit, (m.group(1), m.group(2)))


class MarketTimeframe(Frozen):
    timeframe: Timeframe
    latest_stored_open_ms: int | None  # newest stored candle; null when only a sync_state row exists
    sync_state_present: bool  # says nothing about freshness or completeness


class RulesView(Frozen):
    """Stored exchange trading filters. Not the exchange's current status and not an order approval."""
    base_asset: str
    quote_asset: str
    is_trading: bool  # as last stored, at fetched_at
    tick_size: PlainDecimal
    step_size: PlainDecimal
    min_qty: PlainDecimal
    max_qty: PlainDecimal
    min_notional: PlainDecimal
    source: str
    fetched_at: UtcDatetime


class TickerView(Frozen):
    """Stored 24h snapshot. `exchange_time_ms` is the END of the exchange's 24h window, not the request time."""
    last_price: PlainDecimal
    bid: PlainDecimal | None  # informational top-of-book values, not executable quotes
    ask: PlainDecimal | None
    volume_24h: PlainDecimal
    quote_volume_24h: PlainDecimal
    price_change_pct_24h: PlainDecimal | None
    exchange_time_ms: int | None
    source: str
    fetched_at: UtcDatetime
    freshness: Literal["NOT_EVALUATED"] = "NOT_EVALUATED"


class Market(Frozen):
    exchange: Exchange
    symbol: str
    timeframes: tuple[MarketTimeframe, ...]
    rules: RulesView | None = None  # null: none stored
    ticker: TickerView | None = None  # null: none stored


class MarketsPage(Frozen):
    markets: tuple[Market, ...]
    count: int
    has_more: bool
    next_cursor: str | None
    note: str = Field(default="discovered from stored candles and sync_state only; not a snapshot across pages")


Columns = tuple[InstrumentedAttribute[str], InstrumentedAttribute[str]]


def _after(columns: Columns, key: Key | None) -> list[ColumnElement[bool]]:
    return [] if key is None else [tuple_(*columns) > tuple_(*key)]


# Exchanges and symbols are each ordered only against their own kind (never against each other), so each kind gets
# its own probe: the database must order it exactly like Python's byte order.
_PROBE_SYMBOLS = ("9Z", "A", "A1", "AA", "AB1", "ABC", "Z9", "1A", "XYZUSDT", "XYZ1USDT", "XY2USDT")
_PROBE_EXCHANGES = ("b", "bb", "binance", "bybit", "c", "a")
_VERIFIED: WeakSet[Engine] = WeakSet()


def _invariant(detail: str) -> CandleApiError:
    return CandleApiError(CandleApiCode.READ_INVARIANT_VIOLATED, detail)


def _require_byte_order(symbols: list[str], exchanges: list[str]) -> None:
    if symbols != sorted(_PROBE_SYMBOLS) or exchanges != sorted(_PROBE_EXCHANGES):
        raise _invariant("the database orders text differently from byte order; markets cannot be paged safely")


def _probe_query() -> Select[Any]:
    parts = [select(literal(kind, String).label("k"), literal(v, String).label("v"))
             for kind, probe in (("s", _PROBE_SYMBOLS), ("x", _PROBE_EXCHANGES)) for v in probe]
    probe_rows = union_all(*parts).subquery()
    return select(probe_rows.c.k, probe_rows.c.v).order_by(probe_rows.c.k, probe_rows.c.v)


def _verify_ordering(conn: Connection, engine: Engine) -> None:
    """PostgreSQL only (SQLite is bytewise): ask the database to order the probes once per engine."""
    if engine.dialect.name != "postgresql" or engine in _VERIFIED:
        return
    rows = [(str(r[0]), str(r[1])) for r in conn.execute(_probe_query())]
    _require_byte_order([v for k, v in rows if k == "s"], [v for k, v in rows if k == "x"])
    _VERIFIED.add(engine)


def _seek(conn: Connection, last: Key | None) -> Key | None:
    """The first stored (exchange, symbol) after `last`: one primary-key seek."""
    row = conn.execute(select(CandleRow.exchange, CandleRow.symbol)
                       .where(*_after((CandleRow.exchange, CandleRow.symbol), last))
                       .order_by(CandleRow.exchange, CandleRow.symbol).limit(1)).first()
    return None if row is None else (row[0], row[1])


def _keys(conn: Connection, q: MarketsQuery) -> list[Key]:
    n = q.limit + 1
    sync = [(r[0], r[1]) for r in conn.execute(
        select(SyncStateRow.exchange, SyncStateRow.symbol).distinct()
        .where(*_after((SyncStateRow.exchange, SyncStateRow.symbol), q.after))
        .order_by(SyncStateRow.exchange, SyncStateRow.symbol).limit(n))]
    found: list[Key] = []
    last = q.after
    for _ in range(n):  # loose index scan: one primary-key seek per market, never more than n seeks
        nxt = _seek(conn, last)
        if nxt is None:
            break
        if last is not None and nxt <= last:
            raise _invariant("a key seek did not advance; the read was stopped")
        found.append(nxt)
        last = nxt
    return sorted(set(sync) | set(found))[:n]


def _rules(conn: Connection, keys: list[Key]) -> dict[Key, RulesView]:
    if not keys:
        return {}
    cols = (MarketSymbolRow.exchange, MarketSymbolRow.symbol, MarketSymbolRow.base_asset, MarketSymbolRow.quote_asset,
            MarketSymbolRow.is_trading, MarketSymbolRow.tick_size, MarketSymbolRow.step_size, MarketSymbolRow.min_qty,
            MarketSymbolRow.max_qty, MarketSymbolRow.min_notional, MarketSymbolRow.source, MarketSymbolRow.fetched_at)
    return {(r[0], r[1]): RulesView(
        base_asset=r[2], quote_asset=r[3], is_trading=r[4], tick_size=r[5], step_size=r[6], min_qty=r[7],
        max_qty=r[8], min_notional=r[9], source=r[10], fetched_at=as_utc(r[11]))
        for r in conn.execute(select(*cols).where(tuple_(MarketSymbolRow.exchange, MarketSymbolRow.symbol).in_(keys)))}


def _tickers(conn: Connection, keys: list[Key]) -> dict[Key, TickerView]:
    if not keys:
        return {}
    cols = (TickerRow.exchange, TickerRow.symbol, TickerRow.last_price, TickerRow.bid, TickerRow.ask,
            TickerRow.volume_24h, TickerRow.quote_volume_24h, TickerRow.price_change_pct_24h,
            TickerRow.exchange_time_ms, TickerRow.source, TickerRow.fetched_at)
    return {(r[0], r[1]): TickerView(
        last_price=r[2], bid=r[3], ask=r[4], volume_24h=r[5], quote_volume_24h=r[6], price_change_pct_24h=r[7],
        exchange_time_ms=r[8], source=r[9], fetched_at=as_utc(r[10]))
        for r in conn.execute(select(*cols).where(tuple_(TickerRow.exchange, TickerRow.symbol).in_(keys)))}


def _market(conn: Connection, key: Key, synced: set[str]) -> Market | None:
    exchange, symbol = key
    if exchange not in {e.value for e in Exchange}:
        return None  # a stored exchange this build does not know is not listed
    probes = [select(func.max(CandleRow.open_time_ms)).where(
        CandleRow.exchange == exchange, CandleRow.symbol == symbol, CandleRow.timeframe == tf.value
    ).scalar_subquery().label(tf.value) for tf in Timeframe]
    row = conn.execute(select(*probes)).one()
    frames = tuple(MarketTimeframe(timeframe=tf, latest_stored_open_ms=row[i], sync_state_present=tf.value in synced)
                   for i, tf in enumerate(Timeframe) if row[i] is not None or tf.value in synced)
    return Market(exchange=Exchange(exchange), symbol=symbol, timeframes=frames) if frames else None


def read_markets_page(engine: Engine, q: MarketsQuery) -> MarketsPage:
    """At most limit + 1 markets (the extra one only says whether more exist), found by primary-key seeks."""
    try:
        with engine.connect() as conn:
            if engine.dialect.name == "postgresql":
                conn = conn.execution_options(postgresql_readonly=True, isolation_level="REPEATABLE READ")
            _verify_ordering(conn, engine)
            keys = _keys(conn, q)
            page_keys = keys[:q.limit]
            synced: dict[Key, set[str]] = {k: set() for k in page_keys}
            if page_keys:
                for r in conn.execute(select(SyncStateRow.exchange, SyncStateRow.symbol, SyncStateRow.timeframe)
                                      .where(tuple_(SyncStateRow.exchange, SyncStateRow.symbol).in_(page_keys))):
                    synced[(r[0], r[1])].add(r[2])
            markets = [m for k in page_keys if (m := _market(conn, k, synced[k])) is not None]
            shown = [(m.exchange.value, m.symbol) for m in markets]
            rules, tickers = _rules(conn, shown), _tickers(conn, shown)
            markets = [m.model_copy(update={"rules": rules.get(k), "ticker": tickers.get(k)})
                       for m, k in zip(markets, shown, strict=True)]
    except (DBAPIError, PoolTimeout) as exc:
        raise CandleApiError(CandleApiCode.DATABASE_UNAVAILABLE, "the database could not be read") from exc
    more = len(keys) > q.limit
    last = page_keys[-1] if page_keys else None
    return MarketsPage(markets=tuple(markets), count=len(markets), has_more=more,
                       next_cursor=f"{last[0]}:{last[1]}" if more and last else None)
