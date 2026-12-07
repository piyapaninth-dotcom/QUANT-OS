"""Candle storage on a real migrated database (SQLite always; PostgreSQL 16 when TEST_POSTGRES_URL is set)."""
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal as D

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.exc import StatementError

from tests.test_market_data_validation import FETCHED, NOW, T0, H, candle
from tradeplat.core.timeframes import Timeframe as TF
from tradeplat.db import CandleRow, MarketDataIssue, as_utc, make_sessionmaker
from tradeplat.market_data.models import Exchange
from tradeplat.market_data.repository import (
    IssueKind,
    candle_json,
    read_candles,
    store_batch,
    store_candles,
    stored_gaps,
)
from tradeplat.market_data.validation import normalize_batch

BTC = ("binance", "BTCUSDT", "1h")


@pytest.fixture
def sessions(migrated_db):
    maker = make_sessionmaker(migrated_db)  # also proves the schema check accepts a migrated database
    yield maker
    maker.kw["bind"].dispose()


def hourly(i, **over):
    """The i-th hourly candle counting back from T0 (i=0 is T0 itself)."""
    return candle(open_time_ms=T0 - i * H, provider_close_time_ms=T0 - i * H + H - 1, **over)


def count(s, model):
    return s.scalar(select(func.count()).select_from(model))


# --- exact decimals through a real database ---

@pytest.mark.parametrize("price", [
    D("0.00000001"), D("0.000000000000000001"), D("99999999999999999999.999999999999999999"),
    D("0.12345678901234567"), D("65432.10"), D("1"),
])
def test_prices_come_back_exactly(sessions, price):
    c = candle(open=price, high=price, low=price, close=price, volume=price, quote_volume=price)
    with sessions() as s, s.begin():
        store_candles(s, [c])
    with sessions() as s:
        (back,) = read_candles(s, Exchange.BINANCE, "BTCUSDT", TF.H1)
    assert (back.open, back.high, back.low, back.close, back.volume, back.quote_volume) == (price,) * 6
    assert back == c


def test_sqlite_really_stores_text_and_postgres_a_numeric(sessions):
    with sessions() as s, s.begin():
        store_candles(s, [candle(open=D("0.00000001"), low=D("0.00000001"))])
    with sessions() as s:
        dialect = s.get_bind().dialect.name
        if dialect == "sqlite":
            assert s.execute(text("SELECT typeof(open), open FROM candles")).one() == ("text", "0.00000001")
        else:
            assert s.execute(text("SELECT pg_typeof(open)::text FROM candles")).scalar() == "numeric"
            assert s.execute(text("SELECT open::text FROM candles")).scalar() == "0.000000010000000000"


def test_the_database_layer_refuses_what_does_not_fit_even_if_validation_is_bypassed(sessions):
    row_values = dict(exchange="binance", symbol="BTCUSDT", timeframe="1h", open_time_ms=T0, high=D(1), low=D(1),
                      close=D(1), volume=D(1), source="t", fetched_at=FETCHED, revision=1)
    for bad in (D("0.0000000000000000001"), D("100000000000000000000"), D("NaN"), 0.5):
        with pytest.raises(StatementError) as refused, sessions() as s, s.begin():  # SQLAlchemy wraps the error
            s.add(CandleRow(open=bad, **row_values))
        assert isinstance(refused.value.orig, ValueError | TypeError)
    with sessions() as s:
        assert count(s, CandleRow) == 0


# --- insert-only behaviour ---

def test_new_candles_are_inserted_and_read_back_oldest_first(sessions):
    with sessions() as s, s.begin():
        result = store_candles(s, [hourly(0), hourly(2), hourly(1)])
    assert (result.inserted, result.already_stored, result.conflicts_with_stored) == (3, 0, 0)
    with sessions() as s:
        got = read_candles(s, Exchange.BINANCE, "BTCUSDT", TF.H1)
        assert [c.open_time_ms for c in got] == [T0 - 2 * H, T0 - H, T0]
        from_ = read_candles(s, Exchange.BINANCE, "BTCUSDT", TF.H1, start_ms=T0 - H)
        until = read_candles(s, Exchange.BINANCE, "BTCUSDT", TF.H1, end_ms=T0 - 2 * H)
        assert [c.open_time_ms for c in from_] == [T0 - H, T0]
        assert [c.open_time_ms for c in until] == [T0 - 2 * H]
        assert len(read_candles(s, Exchange.BINANCE, "BTCUSDT", TF.H1, limit=2)) == 2
        assert read_candles(s, Exchange.BINANCE, "ETHUSDT", TF.H1) == []
        assert read_candles(s, Exchange.BINANCE, "BTCUSDT", TF.M5) == []


def test_identical_candle_is_skipped_and_the_stored_row_is_untouched(sessions):
    original = hourly(0, source="first", fetched_at=FETCHED)
    with sessions() as s, s.begin():
        store_candles(s, [original])
    again = hourly(0, source="second", fetched_at=FETCHED + timedelta(minutes=5))  # same values, new provenance
    with sessions() as s, s.begin():
        result = store_candles(s, [again])
    assert (result.inserted, result.already_stored, result.conflicts_with_stored) == (0, 1, 0)
    with sessions() as s:
        row = s.get(CandleRow, (*BTC, T0))
        assert (row.source, as_utc(row.fetched_at), row.revision) == ("first", FETCHED, 1)
        assert count(s, MarketDataIssue) == 0


def test_conflicting_candle_is_kept_out_and_recorded_with_both_versions_in_full(sessions):
    stored = hourly(0, source="first")
    proposed = hourly(0, source="second", close=D("106"), high=D("111"), fetched_at=FETCHED + timedelta(minutes=5))
    with sessions() as s, s.begin():
        store_candles(s, [stored])
    with sessions() as s, s.begin():
        result = store_candles(s, [proposed, hourly(1)])  # a neighbour in the same batch is still stored
    assert (result.inserted, result.conflicts_with_stored) == (1, 1)
    with sessions() as s:
        row = s.get(CandleRow, (*BTC, T0))
        assert (row.close, row.high, row.source, row.revision) == (D("105"), D("110"), "first", 1)  # never overwritten
        (issue,) = s.scalars(select(MarketDataIssue)).all()
        assert (issue.kind, issue.status) == (IssueKind.CONFLICTING_CANDLE, "OPEN")
        assert (issue.severity, issue.occurrences) == ("ERROR", 1)
        assert (issue.exchange, issue.symbol, issue.timeframe, issue.open_time_ms) == (*BTC, T0)
        assert issue.stored_values == {**candle_json(stored), "revision": 1}  # the original, in full
        assert issue.proposed_values == [candle_json(proposed)]  # the proposal, in full
        assert issue.stored_values["close"] == "105" and issue.proposed_values[0]["close"] == "106"


def test_the_same_conflict_again_counts_an_occurrence_instead_of_a_new_issue(sessions):
    with sessions() as s, s.begin():
        store_candles(s, [hourly(0)])
    for later in (5, 10, 15):
        with sessions() as s, s.begin():
            store_candles(s, [hourly(0, close=D("106"), fetched_at=FETCHED + timedelta(minutes=later))])
    with sessions() as s:
        (issue,) = s.scalars(select(MarketDataIssue)).all()
        assert issue.occurrences == 3
        assert as_utc(issue.last_seen_at) > as_utc(issue.first_seen_at)


def test_a_different_conflicting_version_is_a_separate_issue(sessions):
    with sessions() as s, s.begin():
        store_candles(s, [hourly(0)])
        store_candles(s, [hourly(0, close=D("106"))])
        store_candles(s, [hourly(0, close=D("107"))])
    with sessions() as s:
        assert count(s, MarketDataIssue) == 2


def test_numerically_equal_candles_are_identical_not_conflicts(sessions):
    with sessions() as s, s.begin():
        store_candles(s, [hourly(0, close=D("105"))])
        result = store_candles(s, [hourly(0, close=D("105.0000"))])
    assert (result.already_stored, result.conflicts_with_stored) == (1, 0)


def test_same_time_on_another_symbol_or_timeframe_is_not_a_conflict(sessions):
    with sessions() as s, s.begin():
        result = store_candles(s, [hourly(0), hourly(0, symbol="ETHUSDT", close=D("104")),
                                   hourly(0, exchange=Exchange.BYBIT, close=D("103"))])
    assert result.inserted == 3 and result.conflicts_with_stored == 0


def test_invalid_or_duplicated_input_is_refused_and_nothing_is_written(sessions):
    for bad_input in ([hourly(1), hourly(0, high=D("1"))],  # structurally invalid
                      [hourly(1), hourly(0), hourly(0)],  # two candles for one slot
                      [hourly(0, low=D("0.0000000000000000001"))]):  # does not fit the exact-decimal column
        with pytest.raises(ValueError), sessions() as s, s.begin():
            store_candles(s, bad_input)
    with sessions() as s:
        assert count(s, CandleRow) == 0


def test_stored_timestamps_come_back_as_utc_even_when_given_in_another_zone(sessions):
    bangkok = datetime(2026, 12, 7, 20, 0, 5, tzinfo=timezone(timedelta(hours=7)))
    with sessions() as s, s.begin():
        store_candles(s, [hourly(0, fetched_at=bangkok)])
    with sessions() as s:
        (back,) = read_candles(s, Exchange.BINANCE, "BTCUSDT", TF.H1)
    assert back.fetched_at == FETCHED and back.fetched_at.utcoffset() == timedelta(0) and back.fetched_at.tzinfo == UTC


# --- whole batches from normalize_batch ---

def test_store_batch_stores_accepted_and_records_everything_else(sessions):
    good = hourly(1)
    bad = hourly(2, high=D("1"))  # invalid
    clash_a, clash_b = hourly(3, close=D("101")), hourly(3, close=D("102"))  # disagree inside the response
    forming = candle(open_time_ms=T0 + H, provider_close_time_ms=T0 + 2 * H - 1)  # still in progress: dropped
    batch = normalize_batch([clash_b, good, bad, clash_a, forming], NOW)
    with sessions() as s, s.begin():
        result = store_batch(s, batch)
    assert (result.inserted, result.rejected_recorded, result.duplicate_conflicts_recorded) == (1, 1, 1)
    with sessions() as s:
        assert [c.open_time_ms for c in read_candles(s, Exchange.BINANCE, "BTCUSDT", TF.H1)] == [good.open_time_ms]
        by_kind = {i.kind: i for i in s.scalars(select(MarketDataIssue))}
        assert set(by_kind) == {IssueKind.INVALID_CANDLE, IssueKind.CONFLICTING_DUPLICATE}
        assert "HIGH_BELOW_LOW" in by_kind[IssueKind.INVALID_CANDLE].detail
        dup = by_kind[IssueKind.CONFLICTING_DUPLICATE]
        assert [p["close"] for p in dup.proposed_values] == ["102", "101"]  # arrival order, both kept in full
        assert dup.stored_values is None


def test_the_same_response_conflict_in_another_order_is_the_same_issue(sessions):
    a, b = hourly(3, close=D("101")), hourly(3, close=D("102"))
    with sessions() as s, s.begin():
        store_batch(s, normalize_batch([a, b], NOW))
        store_batch(s, normalize_batch([b, a], NOW))
    with sessions() as s:
        (issue,) = s.scalars(select(MarketDataIssue)).all()
        assert issue.occurrences == 2


def test_a_failed_transaction_leaves_no_candles_and_no_issues(sessions):
    copies = [hourly(3, close=D("101")), hourly(3, close=D("102"))]
    batch = normalize_batch([hourly(1), hourly(2, high=D("1")), *copies], NOW)
    with pytest.raises(RuntimeError, match="boom"), sessions() as s, s.begin():
        store_batch(s, batch)
        assert count(s, CandleRow) == 1 and count(s, MarketDataIssue) == 2  # visible inside the transaction...
        raise RuntimeError("boom")
    with sessions() as s:
        assert count(s, CandleRow) == 0 and count(s, MarketDataIssue) == 0  # ...gone after the rollback


# --- gaps ---

def test_stored_gaps_report_missing_slots_and_invent_nothing(sessions):
    with sessions() as s, s.begin():
        store_candles(s, [hourly(4), hourly(3), hourly(0)])
    with sessions() as s:
        gaps = stored_gaps(s, Exchange.BINANCE, "BTCUSDT", TF.H1, T0 - 4 * H, T0)
        assert [(g.first_open_ms, g.last_open_ms, g.count) for g in gaps] == [(T0 - 2 * H, T0 - H, 2)]
        assert count(s, CandleRow) == 3  # looking for gaps stored nothing
        assert stored_gaps(s, Exchange.BINANCE, "BTCUSDT", TF.H1, T0 - 4 * H, T0 - 3 * H) == ()
        assert stored_gaps(s, Exchange.BINANCE, "ETHUSDT", TF.H1, T0, T0)[0].count == 1  # nothing stored at all


# --- the same JSON on every database ---

def test_issue_snapshots_use_the_same_number_text_on_every_database(sessions):
    """PostgreSQL pads NUMERIC to 18 places; the stored values in an issue must still read "105", not "105.000…"."""
    with sessions() as s, s.begin():
        store_candles(s, [candle(close=D("105"), volume=D("12.5"), open=D("0.00000001"), low=D("0.00000001"),
                                 high=D("110"))])
        store_candles(s, [candle(close=D("106"), volume=D("12.5"), open=D("0.00000001"), low=D("0.00000001"),
                                 high=D("110"), source="other")])
    with sessions() as s:
        stored = s.scalar(select(MarketDataIssue)).stored_values
    assert (stored["close"], stored["volume"], stored["open"], stored["high"]) == ("105", "12.5", "0.00000001", "110")
