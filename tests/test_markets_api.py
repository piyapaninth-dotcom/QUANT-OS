"""Read-only market discovery (M2-C4c). Tests using `db` run on SQLite and, in CI, on PostgreSQL."""
import ast
import json
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import pytest
from sqlalchemy import event, func, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from tests import test_lease, test_sync_writers
from tests.test_candle_api import MON, H, add
from tests.test_freshness_repository import ETH, put
from tests.test_metadata_policy import sym as rules_info
from tests.test_metadata_policy import tick
from tradeplat.core.config import ROOT
from tradeplat.core.timeframes import Timeframe
from tradeplat.db import CandleRow, MarketSymbolRow, SyncStateRow, TickerRow
from tradeplat.market_data import markets_api as api
from tradeplat.market_data.candle_api import CandleApiCode, CandleApiError
from tradeplat.market_data.lease import MetadataRefused, _apply_symbols, _apply_tickers
from tradeplat.market_data.markets_api import parse_markets_query, read_markets_page
from tradeplat.market_data.models import Exchange

db = test_sync_writers.db
engine, quick = test_lease.engine, test_lease.quick
sqlite_engine, stand_in = test_lease.sqlite_engine, test_lease.stand_in
BTC = "BTCUSDT"
H1, M5, D1 = Timeframe.H1, Timeframe.M5, Timeframe.D1


def read(engine_, **kw):
    return read_markets_page(engine_, parse_markets_query(**kw))


def sync_only(engine_, symbol, tf=H1, exchange="binance"):
    with Session(engine_) as s, s.begin():
        s.add(SyncStateRow(exchange=exchange, symbol=symbol, timeframe=tf.value, consecutive_failures=0))


def many(engine_, symbols):
    with Session(engine_) as s, s.begin():
        for sym in symbols:
            s.add(CandleRow(exchange="binance", symbol=sym, timeframe="1h", open_time_ms=0, open=1, high=1, low=1,
                            close=1, volume=1, source="t", fetched_at=datetime.now(UTC)))


def keys(page):
    return [(m.exchange.value, m.symbol) for m in page.markets]


def code(**kw):
    with pytest.raises(CandleApiError) as e:
        parse_markets_query(**kw)
    return e.value.code


# --- validation ---

def test_defaults_and_limits():
    q = parse_markets_query()
    assert (q.limit, q.after) == (100, None)
    assert parse_markets_query(limit=1).limit == 1 and parse_markets_query(limit=200).limit == 200


@pytest.mark.parametrize("kw, expected", [
    ({"limit": 0}, CandleApiCode.LIMIT_OUT_OF_RANGE), ({"limit": 201}, CandleApiCode.LIMIT_OUT_OF_RANGE),
    ({"limit": -1}, CandleApiCode.LIMIT_OUT_OF_RANGE), ({"limit": True}, CandleApiCode.LIMIT_OUT_OF_RANGE),
    ({"limit": "5"}, CandleApiCode.LIMIT_OUT_OF_RANGE), ({"limit": 1.5}, CandleApiCode.LIMIT_OUT_OF_RANGE),
    ({"after": "BTCUSDT"}, CandleApiCode.INVALID_CURSOR), ({"after": "binance:"}, CandleApiCode.INVALID_CURSOR),
    ({"after": "kraken:BTCUSDT"}, CandleApiCode.INVALID_CURSOR),
    ({"after": "binance:btcusdt"}, CandleApiCode.INVALID_CURSOR),
    ({"after": "binance:BTC' OR 1=1--"}, CandleApiCode.INVALID_CURSOR),
    ({"after": "binance:BTCUSDT:x"}, CandleApiCode.INVALID_CURSOR), ({"after": 5}, CandleApiCode.INVALID_CURSOR),
    ({"after": ""}, CandleApiCode.INVALID_CURSOR),
])
def test_bad_input_is_rejected_with_a_specific_code(kw, expected):
    assert code(**kw) is expected


def test_a_good_cursor_is_split_into_exchange_and_symbol():
    assert parse_markets_query(after="binance:BTCUSDT").after == ("binance", BTC)


# --- discovery ---

def test_an_empty_database_gives_an_empty_page(db):
    p = read(db)
    assert (p.markets, p.count, p.has_more, p.next_cursor) == ((), 0, False, None)


def test_the_ingestion_plan_symbols_do_not_appear_unless_stored(db):
    add(db, [0], symbol="XRPUSDT")
    assert keys(read(db)) == [("binance", "XRPUSDT")]  # no BTCUSDT or ETHUSDT invented from any plan


def test_a_candle_only_market_lists_its_timeframe_with_the_newest_open_time(db):
    add(db, [0, 3])
    (m,) = read(db).markets
    (tf,) = m.timeframes
    assert (tf.timeframe, tf.latest_stored_open_ms, tf.sync_state_present) == (H1, MON + 3 * H, False)


def test_a_sync_state_only_market_is_listed_with_a_null_newest_time(db):
    sync_only(db, "SOLUSDT", D1)
    (m,) = read(db).markets
    (tf,) = m.timeframes
    assert (m.symbol, tf.timeframe, tf.latest_stored_open_ms, tf.sync_state_present) == ("SOLUSDT", D1, None, True)


def test_mixed_markets_merge_into_one_sorted_list_without_duplicates(db):
    put(db, (Exchange.BINANCE, BTC, H1), 1, 2)  # candles + sync row
    add(db, [0], symbol="ADAUSDT")  # candles only
    sync_only(db, "SOLUSDT")  # sync only
    sync_only(db, BTC, M5)  # a second timeframe of BTC, sync only
    p = read(db)
    assert keys(p) == [("binance", "ADAUSDT"), ("binance", BTC), ("binance", "SOLUSDT")]
    btc = p.markets[1]
    assert [(t.timeframe, t.sync_state_present, t.latest_stored_open_ms is None) for t in btc.timeframes] == [
        (M5, True, True), (H1, True, False)]


def test_timeframes_follow_the_enum_order_not_alphabetical_or_insertion_order(db):
    for tf in (Timeframe.W1, Timeframe.M1, Timeframe.H4, Timeframe.M30):
        add(db, [0], tf=tf)
    assert [t.timeframe for t in read(db).markets[0].timeframes] == [
        Timeframe.M1, Timeframe.M30, Timeframe.H4, Timeframe.W1]


def test_rules_and_ticker_are_null_and_never_zero(db):
    add(db, [0])
    body = json.loads(read(db).model_dump_json())
    assert body["markets"][0]["rules"] is None and body["markets"][0]["ticker"] is None
    assert set(body["markets"][0]) == {"exchange", "symbol", "timeframes", "rules", "ticker"}


def test_another_exchange_is_listed_separately_and_ordered_first_by_exchange(db):
    with Session(db) as s, s.begin():
        s.add(SyncStateRow(exchange="bybit", symbol="AAAUSDT", timeframe="1h", consecutive_failures=0))
    add(db, [0], symbol="ZZZUSDT")
    assert keys(read(db)) == [("binance", "ZZZUSDT"), ("bybit", "AAAUSDT")]


def test_an_exchange_this_build_does_not_know_is_not_listed(db):
    with Session(db) as s, s.begin():
        s.add(SyncStateRow(exchange="zzz", symbol="BTCUSDT", timeframe="1h", consecutive_failures=0))
    add(db, [0])
    assert keys(read(db)) == [("binance", BTC)]


# --- pagination ---

def test_the_cursor_is_exclusive_and_has_more_is_exact(db):
    for sym in ("AAAUSDT", "BBBUSDT", "CCCUSDT", "DDDUSDT", "EEEUSDT"):
        add(db, [0], symbol=sym)
    first = read(db, limit=2)
    assert keys(first) == [("binance", "AAAUSDT"), ("binance", "BBBUSDT")]
    assert first.has_more is True and first.next_cursor == "binance:BBBUSDT"
    second = read(db, limit=2, after=first.next_cursor)
    assert keys(second) == [("binance", "CCCUSDT"), ("binance", "DDDUSDT")] and second.next_cursor == "binance:DDDUSDT"
    last = read(db, limit=2, after=second.next_cursor)
    assert keys(last) == [("binance", "EEEUSDT")] and (last.has_more, last.next_cursor) == (False, None)


def test_a_page_that_exactly_fills_the_limit_has_no_more(db):
    for sym in ("AAAUSDT", "BBBUSDT"):
        add(db, [0], symbol=sym)
    p = read(db, limit=2)
    assert p.count == 2 and p.has_more is False and p.next_cursor is None


def test_a_cursor_pointing_at_nothing_still_continues_after_it(db):
    for sym in ("AAAUSDT", "CCCUSDT"):
        add(db, [0], symbol=sym)
    assert keys(read(db, after="binance:BBBUSDT")) == [("binance", "CCCUSDT")]


def test_more_than_200_markets_are_never_silently_truncated(db):
    symbols = [f"S{n:04d}USDT" for n in range(450)]
    many(db, symbols[:300])  # candle-only
    for sym in symbols[300:]:
        sync_only(db, sym)  # sync-only
    seen, after, pages = [], None, 0
    while True:
        p = read(db, limit=200, after=after)
        pages += 1
        seen += [m.symbol for m in p.markets]
        if not p.has_more:
            break
        after = p.next_cursor
    assert pages == 3 and seen == symbols  # sorted, no duplicate, no skip


def test_a_market_with_both_candles_and_sync_rows_is_listed_once_across_pages(db):
    for sym in ("AAAUSDT", "BBBUSDT", "CCCUSDT"):
        put(db, (Exchange.BINANCE, sym, H1), 1)
    seen = []
    after = None
    while True:
        p = read(db, limit=1, after=after)
        seen += keys(p)
        if not p.has_more:
            break
        after = p.next_cursor
    assert seen == [("binance", s) for s in ("AAAUSDT", "BBBUSDT", "CCCUSDT")]


# --- cost, failure, safety ---

def test_discovery_uses_seeks_not_a_scan_of_the_candle_history(db):
    many(db, [f"S{n:03d}USDT" for n in range(30)])
    seen = []
    listener = lambda c, cur, stmt, params, ctx, many_: seen.append(stmt)  # noqa: E731
    event.listen(db, "before_cursor_execute", listener)
    try:
        read(db, limit=5)
    finally:
        event.remove(db, "before_cursor_execute", listener)
    assert all(s.lstrip().upper().startswith("SELECT") for s in seen)
    assert not [s for s in seen if "DISTINCT" in s.upper() and "FROM candles" in s]
    # the once-per-engine PostgreSQL ordering probe touches neither market table, so it is not counted here
    reads = [s for s in seen if "FROM candles" in s or "FROM sync_state" in s or "candles" in s]
    assert len(reads) <= 1 + (5 + 1) + 1 + 5  # sync keys + candle seeks + sync facts + one probe per market


def test_a_database_failure_is_sanitized(db):
    class Dead:
        dialect = db.dialect

        def connect(self):
            raise OperationalError("SELECT secret FROM candles", {"password": "hunter2"}, Exception("host=10.0.0.1"))

    with pytest.raises(CandleApiError) as e:
        read_markets_page(Dead(), parse_markets_query())  # type: ignore[arg-type]
    shown = f"{e.value} {e.value.detail}"
    assert e.value.code is CandleApiCode.DATABASE_UNAVAILABLE
    assert not any(w in shown for w in ("SELECT", "hunter2", "10.0.0.1", "secret"))


def test_reading_writes_nothing(db):
    add(db, [0])
    sync_only(db, ETH)

    def count():
        with Session(db) as s:
            return tuple(s.scalar(select(func.count()).select_from(m)) for m in (CandleRow, SyncStateRow))

    before = count()
    read(db)
    assert count() == before


def test_the_module_has_no_network_provider_lease_worker_write_or_plan_dependency():
    source = Path(ROOT, "tradeplat", "market_data", "markets_api.py").read_text(encoding="utf-8")
    imported = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            imported |= {a.name for a in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module)
    banned = ("httpx", "requests", "threading", "asyncio", "socket", "tradeplat.market_data.providers",
              "tradeplat.market_data.lease", "tradeplat.market_data.backfill", "tradeplat.market_data.ingestion",
              "tradeplat.market_data.repository", "tradeplat.market_data.corrections", "tradeplat.market_data.health",
              "tradeplat.market_data.freshness", "tradeplat.trading", "tradeplat.api")
    assert not any(m.startswith(banned) for m in imported), imported
    for word in ("DEFAULT_PLAN", "HEALTH_SERIES", "BTCUSDT", "ETHUSDT", ".commit(", "utcnow", "Session(", "insert(",
                 "update(", "delete("):
        assert word not in source, word


# --- hardening (M2-C4d): progress invariant, seek budget, ordering contract ---

class FakeResult:
    def __init__(self, rows):
        self.rows = rows

    def first(self):
        return self.rows[0] if self.rows else None

    def __iter__(self):
        return iter(self.rows)


class FakeConn:
    """Answers the sync-key query with nothing and every candle seek from a script; counts the calls."""

    def __init__(self, seeks):
        self.seeks, self.calls = iter(seeks), 0

    def execute(self, stmt):
        self.calls += 1
        if self.calls == 1:
            return FakeResult([])  # the sync_state key query
        row = next(self.seeks, None)
        return FakeResult([] if row is None else [row])


def keys_from(seeks, limit=3, after=None):
    conn = FakeConn(seeks)
    return api._keys(conn, parse_markets_query(limit=limit, after=after)), conn.calls


def test_normal_progression_stops_after_limit_plus_one_seeks():
    seeks = [("binance", f"S{n}USDT") for n in range(100)]
    found, calls = keys_from(seeks, limit=3)
    assert found == seeks[:4] and calls == 1 + 4  # one sync query + limit + 1 seeks, no more


@pytest.mark.parametrize("script", [
    [("binance", "AAAUSDT"), ("binance", "AAAUSDT")],  # a repeated key
    [("binance", "BBBUSDT"), ("binance", "AAAUSDT")],  # an earlier key
    [("binance", "AAAUSDT")] * 50,  # a seek that never advances
])
def test_a_seek_that_does_not_advance_raises_instead_of_looping(script):
    with pytest.raises(CandleApiError) as e:
        keys_from(script, limit=3)
    assert e.value.code is CandleApiCode.READ_INVARIANT_VIOLATED
    assert not any(w in f"{e.value} {e.value.detail}" for w in ("SELECT", "candles", "sqlite", "AAAUSDT"))


def test_a_first_seek_not_after_the_cursor_is_refused():
    with pytest.raises(CandleApiError) as e:
        keys_from([("binance", "AAAUSDT")], after="binance:AAAUSDT")
    assert e.value.code is CandleApiCode.READ_INVARIANT_VIOLATED


def test_the_seek_budget_is_finite_even_if_the_database_keeps_answering():
    increasing = ((("binance", f"S{n:06d}USDT")) for n in range(10**9))
    conn = FakeConn(increasing)
    api._keys(conn, parse_markets_query(limit=5))
    assert conn.calls == 1 + 6


def test_no_partial_page_is_returned_when_the_invariant_fails(db, monkeypatch):
    add(db, [0])
    monkeypatch.setattr(api, "_seek", lambda conn, last: ("binance", "AAAUSDT"))
    with pytest.raises(CandleApiError) as e:
        read(db)
    assert e.value.code is CandleApiCode.READ_INVARIANT_VIOLATED


def test_the_byte_order_probe_accepts_python_order_and_rejects_any_other():
    s, x = sorted(api._PROBE_SYMBOLS), sorted(api._PROBE_EXCHANGES)
    api._require_byte_order(s, x)
    for bad_s, bad_x in ((s[::-1], x), (s, x[::-1]), (s[1:] + s[:1], x), (s, x[1:] + x[:1])):
        with pytest.raises(CandleApiError) as e:
            api._require_byte_order(bad_s, bad_x)
        assert e.value.code is CandleApiCode.READ_INVARIANT_VIOLATED


def test_symbols_and_exchanges_are_probed_separately_never_against_each_other():
    # a locale that interleaves lowercase exchange names with uppercase symbols is harmless: they are never compared
    mixed = sorted(api._PROBE_SYMBOLS + api._PROBE_EXCHANGES, key=str.lower)
    assert mixed != sorted(api._PROBE_SYMBOLS + api._PROBE_EXCHANGES)
    api._require_byte_order(sorted(api._PROBE_SYMBOLS), sorted(api._PROBE_EXCHANGES))


def test_the_database_orders_the_probes_in_byte_order(db):
    with db.connect() as conn:
        rows = [(str(r[0]), str(r[1])) for r in conn.execute(api._probe_query())]
    api._require_byte_order([v for k, v in rows if k == "s"], [v for k, v in rows if k == "x"])
    # on PostgreSQL (CI) this is the real collation check


# --- stored rules and tickers (M2-C5c) ---

def store(engine_, symbols=(), tickers=()):
    with Session(engine_) as s, s.begin():
        if symbols:
            _apply_symbols(s, list(symbols))
        if tickers:
            _apply_tickers(s, list(tickers))


def test_stored_rules_and_ticker_are_presented_exactly_with_provenance(db):
    add(db, [0])
    tiny = Decimal("0.000000000000000001")
    store(db, [rules_info(tick_size=tiny)], [tick(last_price=Decimal("99999999999999999999.999999999999999999"))])
    body = json.loads(read(db).model_dump_json())["markets"][0]
    r, t = body["rules"], body["ticker"]
    assert r["tick_size"] == "0.000000000000000001" and r["max_qty"] == "9000"  # plain strings, never 1E-18
    assert (r["base_asset"], r["quote_asset"], r["is_trading"]) == ("BTC", "USDT", True)
    assert r["source"] == "binance:spot:rest" and r["fetched_at"] == "2026-12-01T00:00:00Z"
    assert t["last_price"] == "99999999999999999999.999999999999999999" and t["bid"] == "99.5"
    assert (t["exchange_time_ms"], t["source"], t["fetched_at"]) == (1000, "binance:spot:rest", "2026-12-01T00:00:00Z")
    assert t["freshness"] == "NOT_EVALUATED"


def test_missing_optional_ticker_values_stay_null_not_zero(db):
    add(db, [0])
    store(db, tickers=[tick(bid=None, ask=None, price_change_pct_24h=None)])
    t = json.loads(read(db).model_dump_json())["markets"][0]["ticker"]
    assert (t["bid"], t["ask"], t["price_change_pct_24h"]) == (None, None, None)


def test_rules_without_ticker_and_ticker_without_rules(db):
    add(db, [0])
    store(db, [rules_info()])
    m = read(db).markets[0]
    assert m.rules is not None and m.ticker is None


def test_metadata_rows_alone_never_create_a_market(db):
    store(db, [rules_info()], [tick()])
    assert read(db).markets == ()


def test_each_market_gets_its_own_metadata_not_a_neighbours(db):
    many(db, ["AAAUSDT", "BBBUSDT", "CCCUSDT"])
    store(db, [rules_info(symbol="AAAUSDT", base_asset="AAA"), rules_info(symbol="CCCUSDT", base_asset="CCC")],
          [tick(symbol="BBBUSDT", last_price=Decimal("2"), bid=None, ask=None)])
    a, b, c = read(db).markets
    assert (a.rules.base_asset, a.ticker) == ("AAA", None)
    assert (b.rules, b.ticker.last_price) == (None, Decimal("2"))
    assert (c.rules.base_asset, c.ticker) == ("CCC", None)


def test_a_refused_update_leaves_the_previous_value_visible(db):
    add(db, [0])
    store(db, [rules_info()], [tick()])
    with pytest.raises(MetadataRefused), Session(db) as s, s.begin():  # same instant, different rules: AMBIGUOUS
        _apply_symbols(s, [rules_info(tick_size=Decimal("0.1"))])
    m = read(db).markets[0]
    assert m.rules.tick_size == Decimal("0.01")


def test_metadata_costs_two_statements_per_page_not_per_market(db):
    many(db, [f"S{n:03d}USDT" for n in range(20)])
    store(db, [rules_info(symbol=f"S{n:03d}USDT", base_asset="S") for n in range(20)])
    seen = []
    listener = lambda c, cur, stmt, params, ctx, many_: seen.append(stmt)  # noqa: E731
    event.listen(db, "before_cursor_execute", listener)
    try:
        read(db, limit=20)
    finally:
        event.remove(db, "before_cursor_execute", listener)
    assert len([x for x in seen if "market_symbols" in x]) == 1 and len([x for x in seen if "FROM tickers" in x]) == 1


def test_metadata_reads_write_nothing(db):
    add(db, [0])
    store(db, [rules_info()], [tick()])
    before = []
    for model in (MarketSymbolRow, TickerRow):
        with Session(db) as s:
            before.append(s.execute(select(*model.__table__.c)).all())
    read(db)
    for model, old in zip((MarketSymbolRow, TickerRow), before, strict=True):
        with Session(db) as s:
            assert s.execute(select(*model.__table__.c)).all() == old


def test_pg_one_snapshot_for_discovery_rules_and_tickers(engine, monkeypatch):
    """Another connection commits a ticker change BETWEEN the rules read and the ticker read of one page."""
    add(engine, [0])
    store(engine, [rules_info()], [tick(last_price=Decimal("100"))])
    real = api._rules

    def rules_then_concurrent_update(conn, keys_):
        out = real(conn, keys_)
        with engine.begin() as other:  # a second, independent connection; its commit is visible to new snapshots
            other.execute(TickerRow.__table__.update().values(last_price=Decimal("555")))
        return out

    monkeypatch.setattr(api, "_rules", rules_then_concurrent_update)
    assert read(engine).markets[0].ticker.last_price == Decimal("100")  # the page's own snapshot
    monkeypatch.undo()
    assert read(engine).markets[0].ticker.last_price == Decimal("555")  # a later page sees the commit
