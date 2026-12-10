"""The read-only freshness storage query (M2-C3b).

Tests using `db` run on the SQLite stand-in and on real PostgreSQL in CI.
"""
import ast
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy import create_engine, event, func, select
from sqlalchemy.orm import Session

from tests import test_lease, test_sync_writers
from tests.binance_helpers import kline_row
from tradeplat.core.config import ROOT
from tradeplat.core.timeframes import Timeframe
from tradeplat.db import CandleRow, SyncStateRow
from tradeplat.market_data.freshness_repository import (
    MAX_SERIES,
    Consistency,
    FreshnessReadError,
    InvalidSeriesPlan,
    SeriesStorageFacts,
    classify,
    read_storage_facts,
)
from tradeplat.market_data.models import Exchange
from tradeplat.market_data.providers.binance.parsing import parse_kline_row
from tradeplat.market_data.repository import store_candles

db = test_sync_writers.db
engine, quick = test_lease.engine, test_lease.quick
sqlite_engine, stand_in = test_lease.sqlite_engine, test_lease.stand_in

MON = 1_693_785_600_000  # 2023-09-04 00:00 UTC, a Monday: on every grid
DUR = {Timeframe.M1: 60_000, Timeframe.M5: 300_000, Timeframe.M15: 900_000, Timeframe.M30: 1_800_000,
       Timeframe.H1: 3_600_000, Timeframe.H4: 14_400_000, Timeframe.D1: 86_400_000, Timeframe.W1: 604_800_000}
BTC, ETH = "BTCUSDT", "ETHUSDT"
PLAN = tuple((Exchange.BINANCE, sym, tf) for sym in (BTC, ETH) for tf in DUR)
H1 = Timeframe.H1
BTC_H1 = (Exchange.BINANCE, BTC, H1)


def put(db_, series, *slots, sync="auto", present=True, success=None):
    """Store candles at MON + n*duration for the given slot numbers, and a sync_state row."""
    exchange, symbol, tf = series
    candles = [parse_kline_row(kline_row(MON + n * DUR[tf], tf), symbol=symbol, timeframe=tf,
                               fetched_at=datetime.now(UTC)) for n in slots]
    with Session(db_) as s, s.begin():
        if candles:
            store_candles(s, candles)
        if present:
            newest = (MON + max(slots) * DUR[tf]) if sync == "auto" and slots else (None if sync == "auto" else sync)
            s.add(SyncStateRow(exchange=exchange.value, symbol=symbol, timeframe=tf.value, consecutive_failures=0,
                               newest_open_time_ms=newest, last_success_at=success))


def facts(db_, plan=PLAN):
    return read_storage_facts(db_, plan)


def one(db_, series=BTC_H1):
    (f,) = facts(db_, [series])
    return f


# --- the facts ---

def test_empty_storage_is_empty_for_all_sixteen_series_in_plan_order(db):
    out = facts(db)
    assert [f.series for f in out] == list(PLAN) and len(out) == 16
    assert all(f.consistency is Consistency.EMPTY and f.latest_candle_open_ms is None and not f.sync_row_present
               and f.sync_newest_open_ms is None and f.last_success_at is None for f in out)


def test_consistent_candle_and_sync_state_report_the_newest_candle(db):
    put(db, BTC_H1, 3, 7, 5)  # stored out of order: the newest is slot 7
    f = one(db)
    assert f.latest_candle_open_ms == MON + 7 * DUR[H1] == f.sync_newest_open_ms
    assert f.consistency is Consistency.CONSISTENT and f.sync_row_present


def test_candles_without_a_sync_row(db):
    put(db, BTC_H1, 1, 2, present=False)
    f = one(db)
    assert f.consistency is Consistency.MISSING_SYNC_STATE and not f.sync_row_present and f.sync_newest_open_ms is None
    assert f.latest_candle_open_ms == MON + 2 * DUR[H1]


def test_sync_ahead_of_the_candles(db):
    put(db, BTC_H1, 1, 2, sync=MON + 9 * DUR[H1])
    f = one(db)
    assert f.consistency is Consistency.SYNC_AHEAD_OF_CANDLES and f.sync_newest_open_ms == MON + 9 * DUR[H1]


def test_sync_row_with_a_mark_but_no_candle_at_all_is_sync_ahead(db):
    put(db, BTC_H1, sync=MON + 4 * DUR[H1])
    f = one(db)
    assert f.latest_candle_open_ms is None and f.consistency is Consistency.SYNC_AHEAD_OF_CANDLES


def test_candles_ahead_of_the_sync_state(db):
    put(db, BTC_H1, 1, 8, sync=MON + 3 * DUR[H1])
    f = one(db)
    assert f.consistency is Consistency.CANDLES_AHEAD_OF_SYNC and f.latest_candle_open_ms == MON + 8 * DUR[H1]


def test_a_sync_row_with_a_null_high_water_mark_is_reported_explicitly_not_as_absent(db):
    put(db, BTC_H1, 1, 2, sync=None)
    f = one(db)
    assert f.sync_row_present and f.sync_newest_open_ms is None
    assert f.consistency is Consistency.SYNC_HIGH_WATER_NULL


def test_a_sync_row_with_a_null_mark_and_no_candles_is_empty_but_the_row_is_still_reported(db):
    put(db, BTC_H1, sync=None)  # for example only failures were ever recorded
    f = one(db)
    assert f.consistency is Consistency.EMPTY and f.sync_row_present is True


def test_last_success_is_returned_as_an_aware_utc_time_and_is_informational(db):
    when = datetime(2026, 12, 10, 12, 30, tzinfo=UTC)
    put(db, BTC_H1, 1, success=when)
    f = one(db)
    assert f.last_success_at == when and f.last_success_at.tzinfo is not None


def test_series_are_kept_apart_across_symbols_and_timeframes(db):
    put(db, (Exchange.BINANCE, BTC, Timeframe.M5), 10)
    put(db, (Exchange.BINANCE, ETH, Timeframe.M5), 20)
    put(db, (Exchange.BINANCE, BTC, Timeframe.W1), 3)
    out = {f.series: f for f in facts(db)}
    assert out[(Exchange.BINANCE, BTC, Timeframe.M5)].latest_candle_open_ms == MON + 10 * DUR[Timeframe.M5]
    assert out[(Exchange.BINANCE, ETH, Timeframe.M5)].latest_candle_open_ms == MON + 20 * DUR[Timeframe.M5]
    assert out[(Exchange.BINANCE, BTC, Timeframe.W1)].latest_candle_open_ms == MON + 3 * DUR[Timeframe.W1]
    assert out[(Exchange.BINANCE, ETH, Timeframe.W1)].consistency is Consistency.EMPTY
    assert out[(Exchange.BINANCE, BTC, Timeframe.H1)].latest_candle_open_ms is None
    assert sum(f.consistency is Consistency.CONSISTENT for f in out.values()) == 3


def test_the_output_order_follows_the_plan_and_results_are_immutable(db):
    put(db, BTC_H1, 4)
    forward, backward = facts(db), facts(db, tuple(reversed(PLAN)))
    assert [f.series for f in backward] == list(reversed(PLAN)) and list(reversed(backward)) == list(forward)
    assert isinstance(forward[0], SeriesStorageFacts)
    with pytest.raises(AttributeError):
        forward[0].consistency = Consistency.CONSISTENT  # type: ignore[misc]


# --- one statement, no writes ---

def test_it_issues_exactly_one_read_only_statement_for_sixteen_series_and_changes_nothing(db):
    put(db, BTC_H1, 1, 2)
    statements = []
    listener = lambda conn, cursor, statement, params, context, many: statements.append(statement)  # noqa: E731
    before = _counts(db)
    event.listen(db, "before_cursor_execute", listener)
    try:
        facts(db)
    finally:
        event.remove(db, "before_cursor_execute", listener)
    assert _counts(db) == before
    assert len(statements) == 1 and statements[0].lstrip().upper().startswith("SELECT"), statements
    assert not any(w in statements[0].upper() for w in ("INSERT", "UPDATE", "DELETE", "FOR UPDATE"))


def _counts(db_):
    with Session(db_) as s:
        return tuple(s.scalar(select(func.count()).select_from(model)) for model in (CandleRow, SyncStateRow))


# --- validation and failure ---

class Untouchable:
    def __getattr__(self, name):
        pytest.fail("a refused plan must not touch the database")


@pytest.mark.parametrize("plan", [
    [], (), "BTCUSDT", None, 5, [BTC_H1, BTC_H1], [(Exchange.BINANCE, BTC)], [("binance", BTC, H1)],
    [(Exchange.BINANCE, "btc", H1)], [(Exchange.BINANCE, BTC, "1h")], [(Exchange.BINANCE, 5, H1)], ["x"],
    [(Exchange.BINANCE, f"S{i:03d}USDT", H1) for i in range(MAX_SERIES + 1)],
])
def test_an_invalid_plan_is_refused_before_any_database_access(plan):
    with pytest.raises(InvalidSeriesPlan):
        read_storage_facts(Untouchable(), plan)  # type: ignore[arg-type]


def test_a_database_that_cannot_be_read_raises_a_typed_error_without_leaking_details(tmp_path):
    secret = tmp_path / "secret-name.db"
    broken = create_engine(f"sqlite:///{secret}")  # no tables: the schema is missing
    with pytest.raises(FreshnessReadError) as caught:
        read_storage_facts(broken, [BTC_H1])
    assert "secret-name" not in str(caught.value) and "candles" not in str(caught.value)
    assert str(caught.value) == "OperationalError" and caught.value.__cause__ is None


def test_a_snapshot_never_shows_half_of_a_concurrent_commit(db):
    if db.dialect.name != "postgresql":
        pytest.skip("needs real concurrent transactions (PostgreSQL CI)")
    with db.connect() as writer, writer.begin():
        # An uncommitted candle and sync row in another transaction are invisible together...
        writer.execute(SyncStateRow.__table__.insert().values(
            exchange="binance", symbol=BTC, timeframe="1h", consecutive_failures=0, newest_open_time_ms=MON))
        assert one(db).consistency is Consistency.EMPTY and not one(db).sync_row_present
    assert one(db).sync_row_present  # ...and the committed row is visible afterwards


# --- the pure classifier ---

@pytest.mark.parametrize("candle, present, newest, expected", [
    (None, False, None, Consistency.EMPTY), (None, True, None, Consistency.EMPTY),
    (None, True, 5, Consistency.SYNC_AHEAD_OF_CANDLES), (None, False, 5, Consistency.SYNC_AHEAD_OF_CANDLES),
    (5, False, None, Consistency.MISSING_SYNC_STATE), (5, True, None, Consistency.SYNC_HIGH_WATER_NULL),
    (5, True, 5, Consistency.CONSISTENT), (5, True, 6, Consistency.SYNC_AHEAD_OF_CANDLES),
    (6, True, 5, Consistency.CANDLES_AHEAD_OF_SYNC), (0, True, 0, Consistency.CONSISTENT),
])
def test_classify_table(candle, present, newest, expected):
    assert classify(candle, present, newest) is expected


def test_the_module_only_reads_and_has_no_network_clock_or_freshness_logic():
    source = Path(ROOT, "tradeplat", "market_data", "freshness_repository.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported |= {a.name for a in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module)
    assert not any(m.startswith(("httpx", "requests", "tradeplat.market_data.providers", "tradeplat.market_data.lease",
                                 "tradeplat.market_data.freshness", "tradeplat.market_data.closure")) for m in imported)
    for banned in (".add(", ".add_all(", ".merge(", ".delete(", "insert(", "update(", "commit(", "utcnow", "time."):
        assert banned not in source, banned
    assert "FRESH" not in source.replace("freshness", "").replace("FreshnessReadError", "")
