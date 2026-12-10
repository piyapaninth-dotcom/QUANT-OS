"""Read-only candle query foundation (M2-C4a). Tests using `db` run on SQLite and, in CI, on PostgreSQL."""
import ast
import json
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import pytest
from sqlalchemy import event, func, select, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from tests import (
    test_lease,  # noqa: E402
    test_sync_writers,
)
from tests.test_freshness_repository import DUR, MON
from tradeplat.core.config import ROOT
from tradeplat.core.timeframes import Timeframe
from tradeplat.db import CandleRow
from tradeplat.market_data import candle_api as api
from tradeplat.market_data.candle_api import CandleApiCode, CandleApiError, parse_query, read_candle_page
from tradeplat.market_data.models import Exchange

db = test_sync_writers.db
engine, quick = test_lease.engine, test_lease.quick
sqlite_engine, stand_in = test_lease.sqlite_engine, test_lease.stand_in
H1, BTC = Timeframe.H1, "BTCUSDT"
H = DUR[H1]
WHEN = datetime(2026, 1, 1, tzinfo=UTC)


def add(engine, slots, tf=H1, symbol=BTC, revision=1, **over):
    with Session(engine) as s, s.begin():
        for n in slots:
            values = dict(open=Decimal("100"), high=Decimal("110"), low=Decimal("90"), close=Decimal("105"),
                          volume=Decimal("12.5"), quote_volume=Decimal("1300.25"), trade_count=42,
                          provider_close_time_ms=MON + n * DUR[tf] + DUR[tf] - 1, source="binance:spot:rest",
                          fetched_at=WHEN, revision=revision) | over
            s.add(CandleRow(exchange="binance", symbol=symbol, timeframe=tf.value, open_time_ms=MON + n * DUR[tf],
                            **values))


def q(**kw):
    base = dict(exchange="binance", symbol=BTC, timeframe="1h", start_ms=MON)
    return parse_query(**(base | kw))


def page(engine, **kw):
    return read_candle_page(engine, q(**kw))


def code(**kw):
    with pytest.raises(CandleApiError) as e:
        q(**kw)
    return e.value.code


# --- validation (no database involved) ---

def test_a_valid_query_has_the_documented_defaults():
    query = q()
    assert (query.exchange, query.symbol, query.timeframe, query.start_ms) == (Exchange.BINANCE, BTC, H1, MON)
    assert (query.end_ms, query.limit, query.after) == (None, 500, None)


@pytest.mark.parametrize("kw, expected", [
    ({"exchange": "kraken"}, CandleApiCode.INVALID_EXCHANGE), ({"exchange": None}, CandleApiCode.INVALID_EXCHANGE),
    ({"symbol": "btcusdt"}, CandleApiCode.INVALID_SYMBOL), ({"symbol": "B"}, CandleApiCode.INVALID_SYMBOL),
    ({"symbol": "BTC;DROP"}, CandleApiCode.INVALID_SYMBOL), ({"symbol": 5}, CandleApiCode.INVALID_SYMBOL),
    ({"timeframe": "2h"}, CandleApiCode.INVALID_TIMEFRAME), ({"timeframe": "1M"}, CandleApiCode.INVALID_TIMEFRAME),
    ({"start_ms": None}, CandleApiCode.MISSING_START),
    ({"start_ms": MON + 1}, CandleApiCode.UNALIGNED_TIME), ({"end_ms": MON + H + 5}, CandleApiCode.UNALIGNED_TIME),
    ({"start_ms": True}, CandleApiCode.UNALIGNED_TIME), ({"start_ms": "0"}, CandleApiCode.UNALIGNED_TIME),
    ({"start_ms": 1.5}, CandleApiCode.UNALIGNED_TIME), ({"start_ms": -H}, CandleApiCode.UNALIGNED_TIME),
    ({"start_ms": api.MAX_TIME_MS + 1}, CandleApiCode.UNALIGNED_TIME),
    ({"end_ms": MON - H}, CandleApiCode.RANGE_INVERTED),
    ({"limit": 0}, CandleApiCode.LIMIT_OUT_OF_RANGE), ({"limit": 1001}, CandleApiCode.LIMIT_OUT_OF_RANGE),
    ({"limit": -1}, CandleApiCode.LIMIT_OUT_OF_RANGE), ({"limit": True}, CandleApiCode.LIMIT_OUT_OF_RANGE),
    ({"limit": "5"}, CandleApiCode.LIMIT_OUT_OF_RANGE),
    ({"after": MON + 1}, CandleApiCode.INVALID_CURSOR), ({"after": MON - H}, CandleApiCode.INVALID_CURSOR),
    ({"after": MON + 5 * H, "end_ms": MON + 4 * H}, CandleApiCode.INVALID_CURSOR),
    ({"after": True}, CandleApiCode.INVALID_CURSOR),
])
def test_invalid_input_is_rejected_with_a_specific_code(kw, expected):
    assert code(**kw) is expected


def test_invalid_input_is_rejected_before_any_database_access(monkeypatch):
    # parse_query takes no engine at all; reading is a separate step that only accepts a validated CandleQuery
    assert "engine" not in parse_query.__code__.co_varnames[:parse_query.__code__.co_argcount + 7]
    with pytest.raises(CandleApiError):
        q(limit=0)


def test_limit_boundaries_and_an_end_equal_to_start_are_accepted():
    assert q(limit=1).limit == 1 and q(limit=1000).limit == 1000
    assert q(end_ms=MON).end_ms == MON


@pytest.mark.parametrize("tf", list(Timeframe), ids=lambda t: t.value)
def test_every_timeframe_accepts_its_own_grid_and_refuses_off_grid(tf):
    ok = parse_query(exchange="binance", symbol=BTC, timeframe=tf.value, start_ms=MON + DUR[tf])
    assert ok.timeframe is tf
    with pytest.raises(CandleApiError) as e:
        parse_query(exchange="binance", symbol=BTC, timeframe=tf.value, start_ms=MON + DUR[tf] + 1)
    assert e.value.code is CandleApiCode.UNALIGNED_TIME


def test_weekly_candles_start_on_monday_utc():
    monday = MON  # 2023-09-04 is a Monday
    assert parse_query(exchange="binance", symbol=BTC, timeframe="1w", start_ms=monday).start_ms == monday
    with pytest.raises(CandleApiError) as e:  # Thursday 00:00 is on the daily grid but not the weekly one
        parse_query(exchange="binance", symbol=BTC, timeframe="1w", start_ms=monday + 3 * DUR[Timeframe.D1])
    assert e.value.code is CandleApiCode.UNALIGNED_TIME


def test_error_text_is_fixed_and_never_echoes_the_input():
    with pytest.raises(CandleApiError) as e:
        q(symbol="secret'; DROP TABLE candles;--")
    assert "DROP" not in str(e.value) and "DROP" not in e.value.detail


# --- reading ---

def test_an_empty_database_and_a_series_without_candles_give_an_empty_page(db):
    p = page(db)
    assert (p.count, p.candles, p.has_more, p.next_after_open_time_ms) == (0, (), False, None)
    assert (p.gaps_within_page.missing_slots, p.gaps_within_page.gaps, p.gaps_within_page.truncated) == (0, (), False)
    add(db, [0], symbol="ETHUSDT")  # another series does not leak in
    assert page(db).count == 0


@pytest.mark.parametrize("tf", list(Timeframe), ids=lambda t: t.value)
def test_each_timeframe_reads_only_its_own_candles(db, tf):
    add(db, [0, 1, 2], tf=tf)
    add(db, [0, 1], tf=H1 if tf is not H1 else Timeframe.M5)
    p = read_candle_page(db, parse_query(exchange="binance", symbol=BTC, timeframe=tf.value, start_ms=MON))
    assert [c.open_time_ms for c in p.candles] == [MON + n * DUR[tf] for n in range(3)] and p.timeframe is tf


def test_range_boundaries_are_inclusive_and_the_order_is_oldest_first(db):
    add(db, [5, 3, 1, 2, 4, 6, 0])
    p = page(db, start_ms=MON + 2 * H, end_ms=MON + 4 * H)
    assert [c.open_time_ms for c in p.candles] == [MON + n * H for n in (2, 3, 4)]
    assert p.count == 3 and p.start_ms == MON + 2 * H and p.end_ms == MON + 4 * H


def test_the_cursor_is_exclusive_and_the_page_flags_are_exact(db):
    add(db, range(10))
    first = page(db, limit=4)
    assert [c.open_time_ms for c in first.candles] == [MON + n * H for n in range(4)]
    assert first.has_more is True and first.next_after_open_time_ms == MON + 3 * H
    second = page(db, limit=4, after=first.next_after_open_time_ms)
    assert [c.open_time_ms for c in second.candles] == [MON + n * H for n in range(4, 8)]
    last = page(db, limit=4, after=second.next_after_open_time_ms)
    assert [c.open_time_ms for c in last.candles] == [MON + 8 * H, MON + 9 * H]
    assert last.has_more is False and last.next_after_open_time_ms is None


def test_a_page_that_exactly_fills_the_limit_with_nothing_after_has_no_more(db):
    add(db, range(4))
    p = page(db, limit=4)
    assert p.count == 4 and p.has_more is False and p.next_after_open_time_ms is None


@pytest.mark.parametrize("limit", [1, 500, 1000])
def test_the_database_is_asked_for_at_most_limit_plus_one_rows(db, limit):
    seen = []
    listener = lambda c, cur, stmt, params, ctx, many: seen.append((stmt, params))  # noqa: E731
    event.listen(db, "before_cursor_execute", listener)
    try:
        page(db, limit=limit)
    finally:
        event.remove(db, "before_cursor_execute", listener)
    (stmt, params), = [x for x in seen if "candles" in x[0]]
    values = list(params if isinstance(params, (tuple, list)) else params.values())
    assert stmt.lstrip().upper().startswith("SELECT")
    if "OFFSET" in stmt.upper():  # SQLite renders a bound offset; it must be 0 (no offset pagination)
        assert values[-1] == 0 and values[-2] == limit + 1
    else:
        assert values[-1] == limit + 1


def test_a_walk_of_2501_candles_in_pages_of_1000_has_no_duplicate_and_no_skip(db):
    add(db, range(2501))
    seen, after, pages = [], None, 0
    while True:
        p = page(db, limit=1000, after=after)
        pages += 1
        seen += [c.open_time_ms for c in p.candles]
        if not p.has_more:
            break
        after = p.next_after_open_time_ms
    assert pages == 3 and seen == [MON + n * H for n in range(2501)]


def test_a_correction_between_pages_changes_content_not_order_or_membership(db):
    add(db, range(6))
    first = page(db, limit=3)
    with Session(db) as s, s.begin():  # what the audited correction command does to a row
        s.execute(update(CandleRow).where(CandleRow.open_time_ms == MON + 4 * H)
                  .values(close=Decimal("999"), revision=2))
    second = page(db, limit=3, after=first.next_after_open_time_ms)
    assert [c.open_time_ms for c in second.candles] == [MON + n * H for n in (3, 4, 5)]
    changed = second.candles[1]
    assert (changed.close, changed.revision, changed.corrected) == (Decimal("999"), 2, True)
    assert all((c.revision, c.corrected) == (1, False) for c in (*first.candles, second.candles[0], second.candles[2]))


def test_a_candle_backfilled_behind_the_cursor_is_not_seen_by_the_walk_in_progress(db):
    add(db, [10, 11, 12, 13])
    first = page(db, limit=2)
    add(db, [5])  # backfilled behind the cursor
    rest = page(db, limit=2, after=first.next_after_open_time_ms)
    walked = [c.open_time_ms for c in (*first.candles, *rest.candles)]
    assert MON + 5 * H not in walked and walked == [MON + n * H for n in (10, 11, 12, 13)]
    assert [c.open_time_ms for c in page(db).candles][0] == MON + 5 * H  # a fresh walk does see it


# --- exact decimals ---

def test_decimals_are_exact_plain_strings_and_no_float_is_ever_created(db):
    add(db, [0], open=Decimal("0.00000001"), high=Decimal("99999999999999999999.999999999999999999"),
        low=Decimal("0.000000000000000001"), close=Decimal("1E+3"), volume=Decimal("0"), quote_volume=None,
        trade_count=None, provider_close_time_ms=None)
    p = page(db)
    text = p.model_dump_json()
    body = json.loads(text, parse_float=lambda s: pytest.fail(f"float in JSON: {s}"))
    c = body["candles"][0]
    assert (c["open"], c["high"], c["low"], c["close"], c["volume"]) == (
        "0.00000001", "99999999999999999999.999999999999999999", "0.000000000000000001", "1000", "0")
    assert (c["quote_volume"], c["trade_count"], c["provider_close_time_ms"]) == (None, None, None)
    assert "e" not in c["open"].lower() and "E-" not in text
    assert isinstance(c["revision"], int) and c["corrected"] is False
    assert c["fetched_at"] == "2026-01-01T00:00:00Z" and c["open_time_ms"] == MON


def test_a_stored_negative_zero_is_served_as_a_plain_zero(db):
    add(db, [0], low=Decimal("-0"), volume=Decimal("-0.0"))
    c = json.loads(page(db).model_dump_json())["candles"][0]
    assert c["low"] == "0" and c["volume"] == "0"


def test_the_response_declares_what_it_does_not_know(db):
    add(db, [0])
    body = json.loads(page(db).model_dump_json())
    assert body["completeness"]["checked"] is False and body["freshness"] == {"evaluated": False}
    assert "scope" in body["gaps_within_page"]


# --- gap metadata ---

def test_gaps_are_measured_between_the_first_and_last_returned_candle_only(db):
    add(db, [0, 1, 4, 5, 9])  # holes: 2-3 and 6-8
    p = page(db, start_ms=MON - 0)
    g = p.gaps_within_page
    assert g.missing_slots == 5 and [(x.first_open_ms, x.last_open_ms, x.count) for x in g.gaps] == [
        (MON + 2 * H, MON + 3 * H, 2), (MON + 6 * H, MON + 8 * H, 3)] and g.truncated is False
    narrow = page(db, start_ms=MON, end_ms=MON + 5 * H)  # the hole at 6-8 is outside this page
    assert narrow.gaps_within_page.missing_slots == 2


def test_gaps_before_the_first_candle_or_after_the_last_are_never_reported(db):
    add(db, [3, 4, 5])
    assert page(db, start_ms=MON).gaps_within_page.missing_slots == 0  # slots 0-2 are missing but out of scope


def test_a_single_candle_page_reports_no_gaps(db):
    add(db, [7])
    assert page(db).gaps_within_page.missing_slots == 0


def test_the_gap_detail_is_capped_but_the_missing_count_stays_exact(db):
    slots = list(range(0, 2 * 150 + 1, 2))  # 151 candles, 150 one-slot holes
    add(db, slots)
    g = page(db).gaps_within_page
    assert len(g.gaps) == api.MAX_GAP_DETAILS == 100 and g.truncated is True and g.missing_slots == 150


# --- failure, safety ---

def test_a_database_failure_is_sanitized(db, monkeypatch):
    class Dead:
        dialect = db.dialect

        def connect(self):
            raise OperationalError("SELECT secret FROM candles", {"password": "hunter2"}, Exception("host=10.0.0.1"))

    with pytest.raises(CandleApiError) as e:
        read_candle_page(Dead(), q())  # type: ignore[arg-type]
    assert e.value.code is CandleApiCode.DATABASE_UNAVAILABLE
    shown = f"{e.value} {e.value.detail}"
    assert not any(w in shown for w in ("SELECT", "hunter2", "10.0.0.1", "secret"))


def test_reading_writes_nothing(db):
    add(db, range(3))

    def count():
        with Session(db) as s:
            return s.scalar(select(func.count()).select_from(CandleRow)), s.scalar(select(func.max(CandleRow.revision)))

    before = count()
    statements = []
    listener = lambda c, cur, stmt, params, ctx, many: statements.append(stmt)  # noqa: E731
    event.listen(db, "before_cursor_execute", listener)
    try:
        page(db)
    finally:
        event.remove(db, "before_cursor_execute", listener)
    assert count() == before and all(s.lstrip().upper().startswith("SELECT") for s in statements)


def test_the_module_has_no_network_provider_lease_worker_write_or_clock_dependency():
    source = Path(ROOT, "tradeplat", "market_data", "candle_api.py").read_text(encoding="utf-8")
    imported = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            imported |= {a.name for a in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module)
    banned = ("httpx", "requests", "threading", "asyncio", "socket", "tradeplat.market_data.providers",
              "tradeplat.market_data.lease", "tradeplat.market_data.backfill", "tradeplat.market_data.ingestion",
              "tradeplat.market_data.repository", "tradeplat.market_data.corrections", "tradeplat.market_data.closure",
              "tradeplat.trading", "tradeplat.api")
    assert not any(m.startswith(banned) for m in imported), imported
    for word in ("utcnow", "datetime.now", "time.time", ".add(", ".commit(", ".delete(", "float("):
        assert word not in source, word
