"""The Binance adapter: pagination, strict parsing, symbols, tickers, server time, and hand-off to existing validation.

Adapter-level tests use a fake transport that returns prepared payloads. Recorded fixtures are real public replies
captured once by the manual probe (tests/fixtures/binance/README.md). No network is used.
"""
from decimal import Decimal as D

import pytest
from sqlalchemy import func, select

from tests.binance_helpers import (
    FETCHED,
    HOSTS,
    FakeHttp,
    filters,
    kline_row,
    klines,
    recorded,
    symbol_entry,
    ticker_item,
)
from tradeplat.core.timeframes import Timeframe as TF
from tradeplat.db import CandleRow, make_sessionmaker
from tradeplat.market_data.closure import MAX_OFFSET_MS, MAX_ROUND_TRIP_MS, ClockMeasurementRejected
from tradeplat.market_data.models import Exchange
from tradeplat.market_data.providers.base import MalformedResponse, UnsupportedInterval, UnsupportedSymbol
from tradeplat.market_data.providers.binance import endpoints, parsing
from tradeplat.market_data.providers.binance.adapter import BinanceSpotAdapter, validate_symbols
from tradeplat.market_data.providers.binance.intervals import from_binance, to_binance
from tradeplat.market_data.repository import store_batch
from tradeplat.market_data.validation import RejectReason, candle_problems, normalize_batch, ticker_problems

BASE = 1_796_000_000_000 - (1_796_000_000_000 % 3_600_000)  # an hour boundary (so also a minute boundary)
MIN = TF.M1.duration_ms


def adapter(*payloads, **kw):
    http = FakeHttp(*payloads)
    return BinanceSpotAdapter(http, now=lambda: FETCHED, **kw), http


def minute_pages(*counts):
    out, at = [], BASE
    for n in counts:
        out.append(klines(at, n, TF.M1))
        at += n * MIN
    return out


# --- pagination ---

def test_pagination_walks_forward_one_thousand_at_a_time():
    a, http = adapter(*minute_pages(1000, 1000, 500))
    end = BASE + 2499 * MIN
    result = a.candles("BTCUSDT", TF.M1, start_ms=BASE, end_ms=end)
    assert (len(result.candles), result.pages, result.truncated, result.next_start_ms) == (2500, 3, False, None)
    assert [c.open_time_ms for c in result.candles] == [BASE + i * MIN for i in range(2500)]  # arrival order
    assert [p["startTime"] for _, p in http.calls] == [BASE, BASE + 1000 * MIN, BASE + 2000 * MIN]
    for path, params in http.calls:
        assert path == endpoints.KLINES
        assert (params["symbol"], params["interval"]) == ("BTCUSDT", "1m")
        assert (params["endTime"], params["limit"]) == (end, 1000)
        assert "timeZone" not in params  # UTC is the default and is never overridden


def test_a_full_page_that_reaches_end_ms_needs_no_second_request():
    a, http = adapter(klines(BASE, 1000, TF.M1))
    result = a.candles("BTCUSDT", TF.M1, start_ms=BASE, end_ms=BASE + 999 * MIN)  # end is the 1000th candle's open
    assert (len(result.candles), result.pages, result.truncated) == (1000, 1, False) and len(http.calls) == 1


def test_a_full_page_short_of_end_ms_asks_again_and_an_empty_reply_ends_it():
    a, http = adapter(klines(BASE, 1000, TF.M1), [])
    result = a.candles("BTCUSDT", TF.M1, start_ms=BASE, end_ms=BASE + 5000 * MIN)
    assert (len(result.candles), result.pages) == (1000, 2) and http.calls[1][1]["startTime"] == BASE + 1000 * MIN


def test_end_ms_is_the_inclusive_open_time_of_the_last_wanted_candle():
    a, http = adapter(klines(BASE, 3, TF.M1))
    result = a.candles("BTCUSDT", TF.M1, start_ms=BASE, end_ms=BASE + 2 * MIN)
    assert result.candles[-1].open_time_ms == BASE + 2 * MIN and http.calls[0][1]["endTime"] == BASE + 2 * MIN


def test_a_candle_opening_after_end_ms_is_a_malformed_reply():
    a, _ = adapter(klines(BASE, 3, TF.M1))
    with pytest.raises(MalformedResponse, match="outside the requested range"):
        a.candles("BTCUSDT", TF.M1, start_ms=BASE, end_ms=BASE + MIN)


def test_a_candle_opening_before_the_cursor_is_a_malformed_reply():
    a, _ = adapter(klines(BASE - MIN, 3, TF.M1))
    with pytest.raises(MalformedResponse, match="outside the requested range"):
        a.candles("BTCUSDT", TF.M1, start_ms=BASE, end_ms=BASE + 5 * MIN)


def test_an_empty_first_reply_is_simply_no_data():
    a, _ = adapter([])
    result = a.candles("BTCUSDT", TF.M1, start_ms=BASE, end_ms=BASE + 10 * MIN)
    assert (result.candles, result.pages, result.truncated) == ((), 1, False)


def test_a_late_listing_returns_only_what_exists_and_leaves_the_gap_to_validation():
    a, _ = adapter(klines(BASE + 5 * MIN, 3, TF.M1))
    result = a.candles("BTCUSDT", TF.M1, start_ms=BASE, end_ms=BASE + 20 * MIN)
    assert [c.open_time_ms for c in result.candles] == [BASE + (5 + i) * MIN for i in range(3)]


def test_the_page_limit_stops_the_fetch_and_says_where_to_resume():
    a, http = adapter(*minute_pages(1000, 1000, 1000))
    result = a.candles("BTCUSDT", TF.M1, start_ms=BASE, end_ms=BASE + 99_999 * MIN, max_pages=2)
    assert (len(result.candles), result.pages, result.truncated) == (2000, 2, True)
    assert result.next_start_ms == BASE + 2000 * MIN and len(http.calls) == 2


def test_the_candle_cap_is_exact_and_the_last_request_asks_only_for_what_remains():
    a, http = adapter(*minute_pages(1000, 500))
    result = a.candles("BTCUSDT", TF.M1, start_ms=BASE, end_ms=BASE + 99_999 * MIN, max_candles=1500)
    assert len(result.candles) == 1500 and result.truncated and result.pages == 2
    assert [p["limit"] for _, p in http.calls] == [1000, 500]
    assert result.next_start_ms == BASE + 1500 * MIN  # resuming here loses and repeats nothing
    assert result.candles[-1].open_time_ms == BASE + 1499 * MIN


class HonestExchange:
    """Answers klines like the real one: candles from startTime, at most `limit`, none past endTime or the data end."""

    def __init__(self, total):
        self.total, self.limits = total, []

    def get_json(self, path, params=None):
        self.limits.append(params["limit"])
        first = (params["startTime"] - BASE) // MIN
        last = min(self.total - 1, (params["endTime"] - BASE) // MIN, first + params["limit"] - 1)
        return type("R", (), {"data": klines(BASE + first * MIN, max(0, last - first + 1), TF.M1)})


@pytest.mark.parametrize("cap", [1, 7, 999, 1000, 1001, 2500])
def test_the_cap_is_never_exceeded_and_resuming_continues_without_gap_or_overlap(cap):
    total = 3000
    exchange = HonestExchange(total)
    a = BinanceSpotAdapter(exchange, now=lambda: FETCHED)
    got, cursor = [], BASE
    while cursor is not None:
        result = a.candles("BTCUSDT", TF.M1, start_ms=cursor, end_ms=BASE + (total - 1) * MIN, max_candles=cap)
        assert len(result.candles) <= cap
        got += [c.open_time_ms for c in result.candles]
        assert (result.next_start_ms is not None) == result.truncated
        if result.truncated:
            assert result.next_start_ms == got[-1] + MIN
        cursor = result.next_start_ms
    assert got == [BASE + i * MIN for i in range(total)]  # everything, once, in order
    assert max(exchange.limits) <= min(1000, cap)


def test_a_reply_with_more_candles_than_the_limit_asked_for_is_malformed():
    a, _ = adapter(klines(BASE, 10, TF.M1))
    with pytest.raises(MalformedResponse, match="limit of 5"):
        a.candles("BTCUSDT", TF.M1, start_ms=BASE, end_ms=BASE + 99 * MIN, max_candles=5)


def test_reaching_the_cap_exactly_at_end_ms_is_complete_not_truncated():
    a, _ = adapter(klines(BASE, 5, TF.M1))
    result = a.candles("BTCUSDT", TF.M1, start_ms=BASE, end_ms=BASE + 4 * MIN, max_candles=5)
    assert len(result.candles) == 5 and not result.truncated and result.next_start_ms is None


def test_max_candles_reached_on_the_final_requested_candle_is_complete():
    a, http = adapter(*minute_pages(1000, 500))
    result = a.candles("BTCUSDT", TF.M1, start_ms=BASE, end_ms=BASE + 1499 * MIN, max_candles=1500)
    assert (len(result.candles), result.pages, result.truncated, result.next_start_ms) == (1500, 2, False, None)
    assert [p["limit"] for _, p in http.calls] == [1000, 500]


def test_max_pages_reached_on_the_final_requested_page_is_complete():
    # a full last page that ends exactly at end_ms
    a, http = adapter(*minute_pages(1000, 1000))
    result = a.candles("BTCUSDT", TF.M1, start_ms=BASE, end_ms=BASE + 1999 * MIN, max_pages=2)
    assert (len(result.candles), result.pages, result.truncated, result.next_start_ms) == (2000, 2, False, None)
    # a short last page
    a, _ = adapter(*minute_pages(1000, 400))
    result = a.candles("BTCUSDT", TF.M1, start_ms=BASE, end_ms=BASE + 5000 * MIN, max_pages=2)
    assert (len(result.candles), result.pages, result.truncated, result.next_start_ms) == (1400, 2, False, None)


def test_a_cap_reached_before_end_ms_is_truncated_with_the_exact_resume_cursor():
    a, http = adapter(*minute_pages(1000, 1000))
    result = a.candles("BTCUSDT", TF.M1, start_ms=BASE, end_ms=BASE + 2000 * MIN, max_pages=2)  # one candle left
    assert result.truncated and result.pages == 2 and result.next_start_ms == BASE + 2000 * MIN
    a, _ = adapter(*minute_pages(1000, 500))
    result = a.candles("BTCUSDT", TF.M1, start_ms=BASE, end_ms=BASE + 1500 * MIN, max_candles=1500)  # one left
    assert result.truncated and result.next_start_ms == BASE + 1500 * MIN
    assert result.candles[-1].open_time_ms == BASE + 1499 * MIN


def test_no_request_is_ever_made_once_either_cap_is_used_up():
    for kw, expected in (({"max_pages": 3}, 3), ({"max_candles": 2000}, 2)):
        a, http = adapter(*minute_pages(*[1000] * 6))
        result = a.candles("BTCUSDT", TF.M1, start_ms=BASE, end_ms=BASE + 99_999 * MIN, **kw)
        assert result.truncated and len(http.calls) == expected == result.pages
        assert http.payloads  # unused replies were left unrequested


def test_a_request_can_never_exceed_the_hard_limits():
    a, http = adapter()
    for kw in ({"max_pages": 0}, {"max_pages": 501}, {"max_candles": 0}, {"max_candles": 500_001}):
        with pytest.raises(ValueError):
            a.candles("BTCUSDT", TF.M1, start_ms=BASE, end_ms=BASE + MIN, **kw)
    assert http.calls == []


def test_pagination_always_terminates_even_if_the_exchange_keeps_sending_full_pages():
    pages = [klines(BASE + i * 1000 * MIN, 1000, TF.M1) for i in range(500)]
    a, http = adapter(*pages)
    result = a.candles("BTCUSDT", TF.M1, start_ms=BASE, end_ms=BASE + 10_000_000 * MIN, max_pages=7)
    assert result.pages == 7 and len(http.calls) == 7


# --- argument validation happens before any request ---

@pytest.mark.parametrize(("start", "end"), [
    (BASE + 1, BASE + 2 * MIN), (BASE, BASE + 30_000), (BASE + 2 * MIN, BASE), (True, BASE), (BASE, 1.5), ("0", "1")])
def test_unaligned_reversed_or_non_integer_times_are_refused(start, end):
    a, http = adapter()
    with pytest.raises(ValueError):
        a.candles("BTCUSDT", TF.M1, start_ms=start, end_ms=end)
    assert http.calls == []


def test_weekly_and_daily_requests_must_sit_on_their_own_grid():
    a, http = adapter()
    monday = 1_794_787_200_000  # a Monday 00:00 UTC (from the recorded weekly candles)
    with pytest.raises(ValueError):
        a.candles("BTCUSDT", TF.W1, start_ms=monday + 86_400_000, end_ms=monday + 7 * 86_400_000)  # a Tuesday
    a2, _ = adapter(klines(monday, 2, TF.W1))
    assert len(a2.candles("BTCUSDT", TF.W1, start_ms=monday, end_ms=monday + 7 * 86_400_000).candles) == 2
    assert http.calls == []


@pytest.mark.parametrize("symbol", ["btcusdt", "BTC/USDT", "BTCUSDT&x=1", "", "B", "X" * 21, " BTCUSDT", "BTCUSDT\n",
                                    "BTC-USDT", "ÄBCUSDT"])
def test_malformed_symbols_are_refused_before_any_request(symbol):
    a, http = adapter()
    with pytest.raises(UnsupportedSymbol):
        a.candles(symbol, TF.H1, start_ms=BASE, end_ms=BASE)
    with pytest.raises(UnsupportedSymbol):
        a.tickers([symbol])
    with pytest.raises(UnsupportedSymbol):
        a.symbols([symbol])
    assert http.calls == []


def test_symbol_lists_must_be_explicit_small_and_a_list():
    for bad in ([], "BTCUSDT", [f"AB{i:02d}USDT" for i in range(21)], [None], [5]):
        with pytest.raises(UnsupportedSymbol):
            validate_symbols(bad)
    assert validate_symbols(["BTCUSDT", "ETHUSDT", "BTCUSDT"]) == ["BTCUSDT", "ETHUSDT"]
    assert len(validate_symbols([f"AB{i:02d}USDT" for i in range(20)])) == 20


def test_only_the_eight_supported_timeframes_map_to_binance_intervals():
    assert {tf: to_binance(tf) for tf in TF} == {TF.M1: "1m", TF.M5: "5m", TF.M15: "15m", TF.M30: "30m", TF.H1: "1h",
                                                 TF.H4: "4h", TF.D1: "1d", TF.W1: "1w"}
    for unsupported in ("3m", "2h", "6h", "8h", "12h", "3d", "1M", "1s", "1H", "", "60"):
        with pytest.raises(UnsupportedInterval):
            from_binance(unsupported)


# --- strict parsing of klines: one bad row rejects the whole page ---

def test_a_row_converts_to_a_canonical_candle():
    (c,) = adapter([kline_row(BASE)])[0].candles("BTCUSDT", TF.H1, start_ms=BASE, end_ms=BASE).candles
    assert (c.exchange, c.symbol, c.timeframe, c.open_time_ms) == (Exchange.BINANCE, "BTCUSDT", TF.H1, BASE)
    assert (c.open, c.high, c.low, c.close, c.volume, c.quote_volume) == (D("100"), D("110"), D("90"), D("105"),
                                                                           D("12.5"), D("1300.25"))
    assert (c.trade_count, c.provider_close_time_ms) == (42, BASE + 3_600_000 - 1)
    assert (c.source, c.fetched_at) == ("binance:spot:rest", FETCHED)
    assert candle_problems(c) == ()


BAD_ROWS = {
    "11 fields": kline_row(BASE)[:11],
    "13 fields": [*kline_row(BASE), "0"],
    "not a list": {"open": "1"},
    "open time as text": kline_row(BASE, f0=str(BASE)),
    "open time bool": kline_row(BASE, f0=True),
    "open time float": kline_row(BASE, f0=1.5),
    "negative open time": kline_row(BASE, f0=-3_600_000),
    "close time null": kline_row(BASE, f6=None),
    "close time text": kline_row(BASE, f6="1"),
    "trade count text": kline_row(BASE, f8="42"),
    "trade count bool": kline_row(BASE, f8=False),
    "negative trade count": kline_row(BASE, f8=-1),
    "price as number": kline_row(BASE, f1=100),
    "price as float": kline_row(BASE, f2=110.5),
    "price empty": kline_row(BASE, f3=""),
    "price scientific": kline_row(BASE, f4="1e-8"),
    "price with spaces": kline_row(BASE, f1=" 100"),
    "price with underscore": kline_row(BASE, f1="1_000"),
    "price NaN": kline_row(BASE, f2="NaN"),
    "price Infinity": kline_row(BASE, f2="Infinity"),
    "price hex": kline_row(BASE, f1="0x10"),
    "price trailing dot": kline_row(BASE, f1="100."),
    "price too long": kline_row(BASE, f1="1" * 41),
    "volume null": kline_row(BASE, f5=None),
    "quote volume null": kline_row(BASE, f7=None),
    "taker volume malformed": kline_row(BASE, f9="x"),
    "taker quote malformed": kline_row(BASE, f10=7),
    "unused field missing text": kline_row(BASE, f11=None),
}


@pytest.mark.parametrize("row", BAD_ROWS.values(), ids=BAD_ROWS.keys())
def test_any_malformed_row_rejects_the_whole_page(row):
    good = [kline_row(BASE + i * 3_600_000) for i in range(5)]
    a, _ = adapter(good + [row | {} if isinstance(row, dict) else row])
    with pytest.raises(MalformedResponse):
        a.candles("BTCUSDT", TF.H1, start_ms=BASE, end_ms=BASE + 10 * 3_600_000)


def test_a_non_list_reply_is_malformed():
    for payload in ({"code": -1}, "x", None, 5):
        a, _ = adapter(payload)
        with pytest.raises(MalformedResponse):
            a.candles("BTCUSDT", TF.H1, start_ms=BASE, end_ms=BASE)


@pytest.mark.parametrize("text", ["0.00000001", "0.000000000000000001", "99999999999999999999.999999999999999999",
                                  "0", "0.00000000", "123456789.12345678", "-5"])
def test_decimals_are_built_from_the_text_and_stay_exact(text):
    (c,) = adapter([kline_row(BASE, f1=text, f5=text)])[0].candles("BTCUSDT", TF.H1, start_ms=BASE, end_ms=BASE).candles
    assert c.open == D(text) and c.volume == D(text) and isinstance(c.open, D)
    assert format(c.open, "f") == format(D(text), "f")  # no float round trip can have happened


def test_zero_volume_and_flat_candles_are_ordinary_data():
    row = kline_row(BASE, o="50", h="50", low="50", c="50", v="0.00000000", qv="0.00000000", trades=0)
    (c,) = adapter([row])[0].candles("BTCUSDT", TF.H1, start_ms=BASE, end_ms=BASE).candles
    assert candle_problems(c) == ()


# --- hand-off to the existing validation (no duplicated logic) ---

def test_the_forming_candle_is_returned_and_dropped_by_normalize_batch():
    page = klines(BASE, 4)  # the 4th opens at BASE + 3h
    now_ms = BASE + 3 * 3_600_000 + 20 * 60_000  # 20 minutes into the 4th candle
    result = adapter(page)[0].candles("BTCUSDT", TF.H1, start_ms=BASE, end_ms=BASE + 3 * 3_600_000)
    assert len(result.candles) == 4  # the adapter never decides closure
    batch = normalize_batch(result.candles, now_ms)
    assert [c.open_time_ms for c in batch.accepted] == [BASE + i * 3_600_000 for i in range(3)]
    assert batch.forming_dropped == 1


def test_duplicates_and_out_of_order_rows_are_left_to_normalize_batch():
    rows = [kline_row(BASE + 3_600_000), kline_row(BASE), kline_row(BASE + 3_600_000), kline_row(BASE + 2 * 3_600_000)]
    result = adapter(rows)[0].candles("BTCUSDT", TF.H1, start_ms=BASE, end_ms=BASE + 2 * 3_600_000)
    assert [c.open_time_ms - BASE for c in result.candles] == [3_600_000, 0, 3_600_000, 7_200_000]  # untouched
    batch = normalize_batch(result.candles, BASE + 100 * 3_600_000)
    assert [c.open_time_ms - BASE for c in batch.accepted] == [0, 3_600_000, 7_200_000]
    assert batch.duplicates_dropped == 1 and not batch.conflicts


def test_disagreeing_copies_of_one_candle_surface_as_a_conflict():
    rows = [kline_row(BASE), kline_row(BASE, c="106")]
    batch = normalize_batch(adapter(rows)[0].candles("BTCUSDT", TF.H1, start_ms=BASE, end_ms=BASE).candles,
                            BASE + 100 * 3_600_000)
    assert batch.accepted == () and len(batch.conflicts) == 1


def test_a_wrong_close_time_is_caught_by_the_existing_validation():
    row = kline_row(BASE, f6=BASE + 12345)
    candles = adapter([row])[0].candles("BTCUSDT", TF.H1, start_ms=BASE, end_ms=BASE).candles
    assert RejectReason.CLOSE_TIME_MISMATCH in candle_problems(candles[0])


# --- symbol information ---

def test_exchange_info_builds_symbol_info_and_risk_rules():
    payload = {"symbols": [symbol_entry("BTCUSDT"), symbol_entry("ETHUSDT", base="ETH")]}
    a, http = adapter(payload)
    result = a.symbols(["BTCUSDT", "ETHUSDT"])
    assert [s.symbol for s in result.symbols] == ["BTCUSDT", "ETHUSDT"] and result.rejected == ()
    btc = result.symbols[0]
    assert (btc.base_asset, btc.quote_asset, btc.is_trading) == ("BTC", "USDT", True)
    assert (btc.tick_size, btc.step_size, btc.min_qty, btc.max_qty, btc.min_notional) == (
        D("0.01"), D("0.00001"), D("0.00001"), D("9000"), D("5"))
    assert btc.to_rules().tick_size == D("0.01")
    # an explicit list, never a fetch-all
    assert http.calls == [(endpoints.EXCHANGE_INFO, {"symbols": '["BTCUSDT","ETHUSDT"]'})]


def test_the_older_min_notional_filter_is_understood_and_notional_wins_when_both_exist():
    only_old = symbol_entry(flt=filters(notional="10", notional_type="MIN_NOTIONAL"))
    assert adapter({"symbols": [only_old]})[0].symbols(["BTCUSDT"]).symbols[0].min_notional == D("10")
    both = symbol_entry(flt=[*filters(notional="7"), {"filterType": "MIN_NOTIONAL", "minNotional": "99"}])
    assert adapter({"symbols": [both]})[0].symbols(["BTCUSDT"]).symbols[0].min_notional == D("7")


@pytest.mark.parametrize(("entry", "reason"), [
    (symbol_entry(flt=filters(notional=None)), "missing_NOTIONAL_filter"),
    (symbol_entry(flt=filters()[1:]), "missing_PRICE_FILTER"),
    (symbol_entry(flt=[filters()[0], *filters()[2:]]), "missing_LOT_SIZE"),
    (symbol_entry(flt=[*filters(), filters()[0]]), "duplicate_filter_PRICE_FILTER"),
    (symbol_entry(flt=filters(tick="0")), "invalid_filters"),
    (symbol_entry(flt=filters(step="0")), "invalid_filters"),
    (symbol_entry(flt=filters(lot_max="0")), "invalid_filters"),
    (symbol_entry(flt=filters(notional="-1")), "invalid_filters"),
    (symbol_entry(flt=filters(lot_min="5", lot_max="1")), "invalid_filters"),
])
def test_symbols_with_missing_or_unusable_filters_are_rejected_with_a_reason(entry, reason):
    result = adapter({"symbols": [entry]})[0].symbols(["BTCUSDT"])
    assert result.symbols == () and [(r.symbol, r.reason) for r in result.rejected] == [("BTCUSDT", reason)]


def test_a_zero_minimum_notional_is_valid_because_the_risk_rules_allow_it():
    info = adapter({"symbols": [symbol_entry(flt=filters(notional="0"))]})[0].symbols(["BTCUSDT"]).symbols[0]
    assert info.min_notional == 0 and info.to_rules().min_notional == 0


def test_trading_status_is_reported_not_assumed():
    for status_, spot, expected in (("TRADING", True, True), ("BREAK", True, False), ("HALT", True, False),
                                    ("TRADING", False, False)):
        entry = symbol_entry(status_=status_, spot=spot)
        assert adapter({"symbols": [entry]})[0].symbols(["BTCUSDT"]).symbols[0].is_trading is expected


@pytest.mark.parametrize("payload", [
    [], {}, {"symbols": "x"}, {"symbols": [5]}, {"symbols": [symbol_entry(spot="yes")]},
    {"symbols": [symbol_entry("BTCUSDT"), symbol_entry("BTCUSDT")]},  # duplicate
    {"symbols": [symbol_entry("BTCUSDT"), symbol_entry("LTCUSDT")]},  # one that was not asked for
    {"symbols": [{**symbol_entry(), "filters": "x"}]}, {"symbols": [{**symbol_entry(), "filters": [3]}]},
    {"symbols": [{**symbol_entry(), "status": ""}]}, {"symbols": [{**symbol_entry(), "baseAsset": None}]},
    {"symbols": [symbol_entry(flt=filters(tick="0.01e0"))]},
])
def test_malformed_exchange_info_is_refused(payload):
    with pytest.raises(MalformedResponse):
        adapter(payload)[0].symbols(["BTCUSDT"])


def test_a_requested_symbol_missing_from_the_reply_is_unsupported():
    with pytest.raises(UnsupportedSymbol):
        adapter({"symbols": [symbol_entry("BTCUSDT")]})[0].symbols(["BTCUSDT", "ETHUSDT"])


# --- tickers ---

def test_tickers_convert_in_the_order_requested_and_ask_for_explicit_symbols_only():
    a, http = adapter([ticker_item("ETHUSDT"), ticker_item("BTCUSDT", lastPrice="48190.53000000")])
    tickers = a.tickers(["BTCUSDT", "ETHUSDT"])
    assert [t.symbol for t in tickers] == ["BTCUSDT", "ETHUSDT"]
    btc = tickers[0]
    assert (btc.last_price, btc.bid, btc.ask, btc.volume_24h, btc.quote_volume_24h) == (
        D("48190.53"), D("100.49"), D("100.51"), D("1234.5"), D("123456.75"))
    assert btc.price_change_pct_24h == D("-1.250") and btc.exchange_time_ms == 1_796_636_757_010
    assert http.calls == [(endpoints.TICKER_24H, {"symbols": '["BTCUSDT","ETHUSDT"]'})]


def test_an_empty_order_book_shows_up_as_a_ticker_problem_not_a_silent_none():
    (t,) = adapter([ticker_item(bidPrice="0.00000000", askPrice="0.00000000")])[0].tickers(["BTCUSDT"])
    assert t.bid == 0 and "non_positive_bid" in ticker_problems(t)


@pytest.mark.parametrize("payload", [
    {}, "x", [5], [ticker_item("BTCUSDT"), ticker_item("BTCUSDT")], [ticker_item("LTCUSDT")], [],
    [ticker_item(lastPrice=100.5)], [ticker_item(lastPrice=None)], [ticker_item(volume="1e3")],
    [ticker_item(closeTime="1")], [ticker_item(closeTime=True)], [ticker_item(priceChangePercent=None)],
    [ticker_item(bidPrice=None)], [{k: v for k, v in ticker_item().items() if k != "quoteVolume"}],
])
def test_malformed_ticker_replies_are_refused(payload):
    with pytest.raises(MalformedResponse):
        adapter(payload)[0].tickers(["BTCUSDT"])


# --- server time uses the existing clock measurement ---

def clock(*values):
    it = iter(values)
    return lambda: next(it)


def test_server_time_measures_the_offset_with_the_round_trip_midpoint():
    a, http = adapter({"serverTime": 10_150}, local_ms=clock(10_000, 10_100))
    offset = a.server_time()
    assert (offset.offset_ms, offset.measured_at_ms) == (10_150 - 10_050, 10_100) and offset.is_plausible
    assert http.calls == [(endpoints.TIME, {})]


@pytest.mark.parametrize(("payload", "before", "after", "error"), [
    ({"serverTime": 10_000}, 10_000, 10_000 + MAX_ROUND_TRIP_MS + 1, ClockMeasurementRejected),  # too slow
    ({"serverTime": 10_000}, 10_100, 10_000, ClockMeasurementRejected),  # local clock went backwards
    ({"serverTime": 0}, 10_000, 10_010, ClockMeasurementRejected),
    ({"serverTime": -5}, 10_000, 10_010, ClockMeasurementRejected),
    ({"serverTime": 10_005 + MAX_OFFSET_MS + 1}, 10_000, 10_010, ClockMeasurementRejected),  # implausible offset
    ({"serverTime": 10_005 - MAX_OFFSET_MS - 1}, 10_000, 10_010, ClockMeasurementRejected),
    ({"serverTime": "10000"}, 10_000, 10_010, MalformedResponse),
    ({"serverTime": 1.5}, 10_000, 10_010, MalformedResponse),
    ({"serverTime": True}, 10_000, 10_010, MalformedResponse),
    ({}, 10_000, 10_010, MalformedResponse),
    ([1], 10_000, 10_010, MalformedResponse),
])
def test_a_measurement_that_breaks_the_existing_limits_is_rejected(payload, before, after, error):
    with pytest.raises(error):
        adapter(payload, local_ms=clock(before, after))[0].server_time()


def test_the_limits_themselves_are_still_accepted():
    ok_slow = adapter({"serverTime": 10_000}, local_ms=clock(10_000, 10_000 + MAX_ROUND_TRIP_MS))[0].server_time()
    assert ok_slow.is_plausible
    edge = adapter({"serverTime": 10_005 + MAX_OFFSET_MS}, local_ms=clock(10_000, 10_010))[0].server_time()
    assert edge.offset_ms == MAX_OFFSET_MS


# --- recorded real replies, both hosts ---

@pytest.mark.parametrize("host", HOSTS)
def test_recorded_exchange_info_parses_into_usable_risk_rules(host):
    result = parsing.parse_exchange_info(recorded(host, "exchangeInfo"), requested=["BTCUSDT", "ETHUSDT"],
                                         fetched_at=FETCHED)
    assert result.rejected == () and [s.symbol for s in result.symbols] == ["BTCUSDT", "ETHUSDT"]
    btc, eth = result.symbols
    assert (btc.tick_size, btc.step_size, btc.min_qty, btc.min_notional) == (
        D("0.01"), D("0.00001"), D("0.00001"), D("5"))
    assert (eth.tick_size, eth.step_size) == (D("0.01"), D("0.0001")) and btc.is_trading and eth.is_trading
    assert btc.to_rules().step_size == D("0.00001")


@pytest.mark.parametrize("host", HOSTS)
@pytest.mark.parametrize(("name", "tf"), [("klines_1h", TF.H1), ("klines_1d", TF.D1), ("klines_1w", TF.W1)])
def test_recorded_klines_are_on_the_grid_and_pass_validation(host, name, tf):
    raw = recorded(host, name)
    assert all(len(row) == 12 for row in raw)
    candles = parsing.parse_klines(raw, symbol="BTCUSDT", timeframe=tf, fetched_at=FETCHED)
    assert len(candles) == len(raw) >= 3
    for c in candles:
        assert candle_problems(c) == (), (c.open_time_ms, candle_problems(c))  # aligned, close time = open + length - 1
    assert normalize_batch(candles, candles[-1].open_time_ms + 2 * tf.duration_ms + 5000).accepted == tuple(candles)


@pytest.mark.parametrize("host", HOSTS)
def test_recorded_tickers_parse(host):
    tickers = parsing.parse_tickers(recorded(host, "ticker24hr"), requested=["BTCUSDT", "ETHUSDT"], fetched_at=FETCHED)
    assert [t.symbol for t in tickers] == ["BTCUSDT", "ETHUSDT"]
    assert all(ticker_problems(t) == () and t.bid is not None and t.ask is not None for t in tickers)


@pytest.mark.parametrize("host", HOSTS)
def test_recorded_server_time_reply_is_understood(host):
    reply = recorded(host, "time")
    t = reply["serverTime"]
    offset = adapter(reply, local_ms=clock(t - 50, t + 50))[0].server_time()
    assert offset.offset_ms == 0


# --- end to end into the repository (SQLite always, PostgreSQL in CI) ---

def test_recorded_candles_flow_through_validation_into_the_repository_and_a_repeat_changes_nothing(migrated_db):
    raw = recorded("data-api", "klines_1h")
    first = int(raw[0][0])
    result = adapter(raw)[0].candles("BTCUSDT", TF.H1, start_ms=first, end_ms=int(raw[-1][0]))
    batch = normalize_batch(result.candles, int(raw[-1][0]) + 2 * 3_600_000 + 5000)
    assert len(batch.accepted) == len(raw) and not batch.rejected and not batch.conflicts
    sessions = make_sessionmaker(migrated_db)
    try:
        with sessions() as s, s.begin():
            stored = store_batch(s, batch)
        assert stored.inserted == len(raw)
        with sessions() as s, s.begin():
            again = store_batch(s, batch)
        assert (again.inserted, again.already_stored, again.conflicts_with_stored) == (0, len(raw), 0)
        with sessions() as s:
            assert s.scalar(select(func.count()).select_from(CandleRow)) == len(raw)
            row = s.scalars(select(CandleRow).order_by(CandleRow.open_time_ms)).first()
            assert (row.open, row.close, row.revision) == (D(raw[0][1]), D(raw[0][4]), 1)
    finally:
        sessions.kw["bind"].dispose()


# --- non-ASCII digits are refused everywhere a price or quantity is read (M2 numeric-grammar fix) ---

UNICODE_NUMBERS = {
    "arabic-indic": "١٢", "extended arabic-indic": "۱۲", "fullwidth": "１２",
    "devanagari": "१२", "mixed ascii and unicode": "1٢", "unicode fraction": "1.٥",
    "unicode after the sign": "-١", "superscript two": "²",
}


@pytest.mark.parametrize("value", UNICODE_NUMBERS.values(), ids=UNICODE_NUMBERS.keys())
def test_the_decimal_helper_rejects_non_ascii_digits(value):
    with pytest.raises(MalformedResponse):
        parsing.decimal(value, "price", endpoints.KLINES)


@pytest.mark.parametrize("field", ["f1", "f2", "f3", "f4", "f5", "f7", "f9", "f10"])
@pytest.mark.parametrize("value", UNICODE_NUMBERS.values(), ids=UNICODE_NUMBERS.keys())
def test_unicode_digits_in_any_candle_field_reject_the_whole_page(field, value):
    good = [kline_row(BASE + i * 3_600_000) for i in range(3)]
    a, _ = adapter(good + [kline_row(BASE + 3 * 3_600_000, **{field: value})])
    with pytest.raises(MalformedResponse):
        a.candles("BTCUSDT", TF.H1, start_ms=BASE, end_ms=BASE + 10 * 3_600_000)


@pytest.mark.parametrize("field", ["lastPrice", "bidPrice", "askPrice", "volume", "quoteVolume", "priceChangePercent"])
@pytest.mark.parametrize("value", UNICODE_NUMBERS.values(), ids=UNICODE_NUMBERS.keys())
def test_unicode_digits_in_any_ticker_field_are_refused(field, value):
    with pytest.raises(MalformedResponse):
        adapter([ticker_item(**{field: value})])[0].tickers(["BTCUSDT"])


@pytest.mark.parametrize("flt", [
    dict(tick="٠.٠١"), dict(step="٠.٠٠٠٠١"), dict(lot_min="０.１"),
    dict(lot_max="٩٠٠٠"), dict(notional="٥")], ids=lambda f: next(iter(f)))
def test_unicode_digits_in_any_exchange_rule_field_are_refused(flt):
    with pytest.raises(MalformedResponse):
        adapter({"symbols": [symbol_entry(flt=filters(**flt))]})[0].symbols(["BTCUSDT"])


def test_ascii_numbers_that_were_valid_are_still_valid_and_exact():
    for ok_text in ("0", "5", "-5", "0.5", "-0.5", "0.00000001", "99999999999999999999.999999999999999999", "1" * 40):
        assert parsing.decimal(ok_text, "x", endpoints.KLINES) == D(ok_text)
    for still_bad in ("+1", "1e3", "1E-8", ".5", "5.", " 1", "1 ", "1_0", "", "NaN", "Infinity", "0x10"):
        with pytest.raises(MalformedResponse):
            parsing.decimal(still_bad, "x", endpoints.KLINES)
