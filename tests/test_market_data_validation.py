import json
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal as D
from itertools import permutations

import pytest
from pydantic import ValidationError

from tests.test_timeframes import ms
from tradeplat.core.timeframes import Timeframe as TF
from tradeplat.market_data.models import Candle, Exchange, SymbolInfo, Ticker
from tradeplat.market_data.validation import (
    RejectReason as R,
)
from tradeplat.market_data.validation import (
    candle_problems,
    find_gaps,
    normalize_batch,
    ticker_problems,
)

T0 = ms(2026, 12, 7, 12)  # 12:00 UTC, a Monday
H = TF.H1.duration_ms
NOW = T0 + 3_600_000 + 5_000  # 13:00:05: the 12:00 hourly candle closed (settle 2 s) and the 13:00 one is forming
FETCHED = datetime(2026, 12, 7, 13, 0, 5, tzinfo=UTC)


def candle(**over):
    d = dict(exchange=Exchange.BINANCE, symbol="BTCUSDT", timeframe=TF.H1, open_time_ms=T0,
             open=D("100"), high=D("110"), low=D("95"), close=D("105"), volume=D("12.5"), quote_volume=D("1300"),
             trade_count=42, provider_close_time_ms=T0 + 3_600_000 - 1, source="test", fetched_at=FETCHED)
    d.update(over)
    return Candle(**d)


# --- models ---

def test_float_prices_are_refused():
    with pytest.raises(ValidationError):
        candle(open=100.5)


def test_nan_and_infinity_cannot_be_built():
    for bad in (D("NaN"), D("Infinity")):
        with pytest.raises(ValidationError):
            candle(high=bad)


def test_unknown_fields_and_naive_times_refused():
    with pytest.raises(ValidationError):
        candle(surprise=1)
    with pytest.raises(ValidationError):
        candle(fetched_at=datetime(2026, 12, 7, 13))


def test_candle_is_immutable():
    with pytest.raises(ValidationError):
        candle().close = D("1")


def test_tiny_prices_serialize_as_plain_strings_not_scientific_notation():
    c = candle(open=D("0.00000001"), high=D("0.00000002"), low=D("0.00000001"), close=D("0.00000002"))
    assert str(D("0.00000001")) == "1E-8"  # the trap this guards against
    out = json.loads(c.model_dump_json())
    assert (out["open"], out["high"]) == ("0.00000001", "0.00000002")
    assert c.model_dump()["open"] == D("0.00000001")  # in Python it stays an exact Decimal


def test_json_round_trip_keeps_exact_decimals():
    c = candle(volume=D("0.12345678901234567"))
    assert Candle.model_validate_json(c.model_dump_json()) == c


# --- single candle checks ---

def test_valid_candle_has_no_problems():
    assert candle_problems(candle()) == ()


def test_zero_volume_is_valid():
    assert candle_problems(candle(volume=D("0"), quote_volume=D("0"))) == ()


@pytest.mark.parametrize(("over", "reason"), [
    ({"open": D("0"), "low": D("0")}, R.NON_POSITIVE_PRICE),
    ({"low": D("-1")}, R.NON_POSITIVE_PRICE),
    ({"high": D("90")}, R.HIGH_BELOW_LOW),
    ({"open": D("111")}, R.OPEN_OUTSIDE_RANGE),
    ({"open": D("94")}, R.OPEN_OUTSIDE_RANGE),
    ({"close": D("111")}, R.CLOSE_OUTSIDE_RANGE),
    ({"close": D("94")}, R.CLOSE_OUTSIDE_RANGE),
    ({"volume": D("-0.1")}, R.NEGATIVE_VOLUME),
    ({"quote_volume": D("-1")}, R.NEGATIVE_QUOTE_VOLUME),
    ({"open_time_ms": T0 + 1, "provider_close_time_ms": None}, R.MISALIGNED_OPEN_TIME),
    ({"timeframe": TF.W1, "provider_close_time_ms": None}, R.MISALIGNED_OPEN_TIME),  # 12:00 is not a Monday 00:00
    ({"provider_close_time_ms": T0 + 3_600_000}, R.CLOSE_TIME_MISMATCH),  # off by one ms
])
def test_each_defect_is_reported(over, reason):
    assert reason in candle_problems(candle(**over))


def test_missing_provider_close_time_is_accepted():
    assert candle_problems(candle(provider_close_time_ms=None)) == ()


def test_all_defects_are_reported_in_a_fixed_order():
    # open -1, high -2, low -1, close 105 (default), volume -1: five different defects at once.
    bad = candle(open=D("-1"), high=D("-2"), low=D("-1"), volume=D("-1"))
    assert candle_problems(bad) == (
        R.NON_POSITIVE_PRICE, R.HIGH_BELOW_LOW, R.OPEN_OUTSIDE_RANGE, R.CLOSE_OUTSIDE_RANGE, R.NEGATIVE_VOLUME,
    )


# --- batches ---

def test_clean_batch_is_sorted_and_accepted():
    a, b = candle(open_time_ms=T0 - 3_600_000, provider_close_time_ms=T0 - 1), candle()
    result = normalize_batch([b, a], NOW)  # arrives out of order
    assert result.accepted == (a, b)
    assert (result.rejected, result.conflicts, result.forming_dropped, result.duplicates_dropped) == ((), (), 0, 0)


def test_forming_candle_is_dropped_not_stored():
    forming = candle(open_time_ms=T0 + 3_600_000, provider_close_time_ms=T0 + 7_200_000 - 1)
    result = normalize_batch([candle(), forming], NOW)
    assert result.accepted == (candle(),)
    assert result.forming_dropped == 1
    assert result.rejected == ()


def test_candle_from_the_future_is_rejected():
    future = candle(open_time_ms=T0 + 2 * 3_600_000, provider_close_time_ms=T0 + 3 * 3_600_000 - 1)
    result = normalize_batch([future], NOW)
    assert result.accepted == ()
    assert result.rejected[0].reasons == (R.FUTURE_CANDLE,)


def test_invalid_candle_is_rejected_with_reasons_and_valid_ones_survive():
    bad = candle(open_time_ms=T0 - 3_600_000, provider_close_time_ms=T0 - 1, high=D("1"))
    result = normalize_batch([bad, candle()], NOW)
    assert result.accepted == (candle(),)
    assert result.rejected[0].candle == bad
    assert R.HIGH_BELOW_LOW in result.rejected[0].reasons


def test_identical_duplicates_collapse_to_one():
    result = normalize_batch([candle(), candle(source="other-page"), candle()], NOW)
    assert result.accepted == (candle(source="other-page"),)  # survivor rule: same fetch time, smallest source
    assert result.duplicates_dropped == 2
    assert result.conflicts == ()


def test_numerically_equal_decimals_are_not_a_conflict():
    result = normalize_batch([candle(close=D("105")), candle(close=D("105.00"))], NOW)
    assert len(result.accepted) == 1
    assert result.conflicts == ()


def test_conflicting_duplicates_store_neither_and_keep_arrival_order():
    first, second = candle(close=D("105")), candle(close=D("106"))
    result = normalize_batch([first, second], NOW)
    assert result.accepted == ()
    assert result.conflicts[0].candidates == (first, second)
    swapped = normalize_batch([second, first], NOW)
    assert swapped.accepted == ()  # same decision whichever arrives first
    assert swapped.conflicts[0].candidates == (second, first)


def test_a_conflict_in_one_slot_does_not_block_other_slots():
    other = candle(open_time_ms=T0 - 3_600_000, provider_close_time_ms=T0 - 1)
    result = normalize_batch([candle(close=D("105")), candle(close=D("106")), other], NOW)
    assert result.accepted == (other,)
    assert len(result.conflicts) == 1


def test_same_open_time_on_different_symbols_is_not_a_duplicate():
    result = normalize_batch([candle(), candle(symbol="ETHUSDT", close=D("106"))], NOW)
    assert len(result.accepted) == 2


def test_batch_result_does_not_depend_on_input_order():
    cs = [candle(open_time_ms=T0 - i * H, provider_close_time_ms=T0 - (i - 1) * H - 1) for i in range(5)]
    assert normalize_batch(cs, NOW).accepted == normalize_batch(cs[::-1], NOW).accepted


def test_empty_batch():
    r = normalize_batch([], NOW)
    assert (r.accepted, r.rejected, r.conflicts, r.forming_dropped, r.duplicates_dropped) == ((), (), (), 0, 0)


# --- gaps ---


def test_no_gaps_when_complete():
    assert find_gaps([T0, T0 + H, T0 + 2 * H], TF.H1, T0, T0 + 2 * H) == ()


def test_gap_in_the_middle():
    (g,) = find_gaps([T0, T0 + 3 * H], TF.H1, T0, T0 + 3 * H)
    assert (g.first_open_ms, g.last_open_ms, g.count) == (T0 + H, T0 + 2 * H, 2)


def test_missing_first_and_last_slots_count():
    gaps = find_gaps([T0 + H], TF.H1, T0, T0 + 2 * H)
    assert [(g.first_open_ms, g.count) for g in gaps] == [(T0, 1), (T0 + 2 * H, 1)]


def test_nothing_stored_means_one_big_gap():
    (g,) = find_gaps([], TF.H1, T0, T0 + 4 * H)
    assert (g.first_open_ms, g.last_open_ms, g.count) == (T0, T0 + 4 * H, 5)


def test_gaps_ignore_order_duplicates_and_out_of_range_values():
    assert find_gaps([T0 + H, T0, T0, T0 - 10 * H, T0 + 9 * H], TF.H1, T0, T0 + H) == ()


def test_single_slot_range():
    assert find_gaps([T0], TF.H1, T0, T0) == ()
    assert find_gaps([], TF.H1, T0, T0)[0].count == 1


def test_weekly_gaps_follow_the_monday_grid():
    w = TF.W1.duration_ms
    monday = ms(2026, 12, 7)
    (g,) = find_gaps([monday - 2 * w, monday], TF.W1, monday - 2 * w, monday)
    assert (g.first_open_ms, g.count) == (monday - w, 1)


def test_gap_scan_rejects_misaligned_input():
    with pytest.raises(ValueError):
        find_gaps([], TF.H1, T0 + 1, T0 + H)
    with pytest.raises(ValueError):
        find_gaps([T0 + 1], TF.H1, T0, T0 + H)
    with pytest.raises(ValueError):
        find_gaps([], TF.H1, T0 + H, T0)


# --- ticker / symbol ---

def ticker(**over):
    d = dict(exchange=Exchange.BINANCE, symbol="BTCUSDT", last_price=D("100"), bid=D("99"), ask=D("101"),
             volume_24h=D("10"), quote_volume_24h=D("1000"), source="test", fetched_at=FETCHED)
    d.update(over)
    return Ticker(**d)


def test_ticker_checks():
    assert ticker_problems(ticker()) == ()
    assert "bid_above_ask" in ticker_problems(ticker(bid=D("102")))
    assert "non_positive_last_price" in ticker_problems(ticker(last_price=D("0")))
    assert "negative_volume" in ticker_problems(ticker(volume_24h=D("-1")))
    assert ticker_problems(ticker(bid=None, ask=None)) == ()


def symbol_info(**over):
    d = dict(exchange=Exchange.BINANCE, symbol="BTCUSDT", base_asset="BTC", quote_asset="USDT", is_trading=True,
             tick_size=D("0.01"), step_size=D("0.00001"), min_qty=D("0.00001"), max_qty=D("9000"),
             min_notional=D("5"), source="test", fetched_at=FETCHED)
    d.update(over)
    return SymbolInfo(**d)


def test_symbol_info_converts_to_the_risk_engines_rules():
    rules = symbol_info().to_rules()
    assert (rules.tick_size, rules.step_size, rules.min_notional) == (D("0.01"), D("0.00001"), D("5"))


def test_unusable_exchange_filters_are_refused_when_converting():
    with pytest.raises(ValidationError):
        symbol_info(tick_size=D("0")).to_rules()


def test_bad_symbol_names_refused():
    for bad in ("btcusdt", "BTC/USDT", "B", "BTC-USDT", "A" * 21):
        with pytest.raises(ValidationError):
            symbol_info(symbol=bad)


# --- duplicates: validate every copy, deterministic in either order (review finding 1) ---

def both_orders(copies, now=NOW):
    return normalize_batch(copies, now), normalize_batch(list(reversed(copies)), now)


def test_identical_valid_copies_pick_the_same_survivor_in_either_order():
    early = candle(source="zzz", fetched_at=FETCHED)
    late = candle(source="aaa", fetched_at=FETCHED + timedelta(seconds=1))
    for result in both_orders([early, late]):
        assert result.accepted == (early,)  # earliest fetch time wins, whatever the arrival order
        assert result.duplicates_dropped == 1


def test_survivor_tie_on_fetch_time_goes_to_the_smallest_source():
    a, b = candle(source="aaa"), candle(source="bbb")
    for result in both_orders([a, b]):
        assert result.accepted == (a,)


def test_same_values_but_different_provider_close_time_is_a_conflict_in_both_orders():
    good = candle()
    wrong_close = candle(provider_close_time_ms=T0 + H, source="other")  # off by 1 ms
    first, second = both_orders([good, wrong_close])
    for result in (first, second):
        assert result.accepted == ()  # neither stored: this used to depend on arrival order
        assert result.rejected == ()
        assert len(result.conflicts) == 1
    assert first.conflicts[0].candidates == (good, wrong_close)  # arrival order preserved
    assert first.conflicts[0].reasons == ((), (R.CLOSE_TIME_MISMATCH,))  # the invalid copy is not hidden
    assert second.conflicts[0].candidates == (wrong_close, good)
    assert second.conflicts[0].reasons == ((R.CLOSE_TIME_MISMATCH,), ())


def test_missing_vs_present_close_time_is_a_conflict():
    for result in both_orders([candle(), candle(provider_close_time_ms=None)]):
        assert len(result.conflicts) == 1


def test_identical_invalid_copies_become_one_recorded_rejection_in_either_order():
    a = candle(high=D("1"), source="aaa")
    b = candle(high=D("1"), source="bbb", fetched_at=FETCHED + timedelta(seconds=5))
    for result in both_orders([a, b]):
        assert result.accepted == ()
        assert [r.candle for r in result.rejected] == [a]  # never silently discarded
        assert R.HIGH_BELOW_LOW in result.rejected[0].reasons
        assert result.duplicates_dropped == 1


def test_valid_copy_and_different_invalid_copy_conflict_in_both_orders():
    valid, invalid = candle(), candle(high=D("1"))
    first, second = both_orders([valid, invalid])
    for result in (first, second):
        assert result.accepted == () and result.rejected == () and len(result.conflicts) == 1
    assert first.conflicts[0].reasons[1] != ()


def test_every_arrival_order_of_three_copies_gives_the_same_outcome():
    copies = [candle(source="a"), candle(source="b", fetched_at=FETCHED + timedelta(seconds=1)), candle(source="c")]
    outcomes = {(r.accepted, r.rejected, r.duplicates_dropped) for p in permutations(copies)
                for r in [normalize_batch(p, NOW)]}
    assert len(outcomes) == 1
    conflicting = copies[:2] + [candle(close=D("106"), source="d")]
    assert {len(normalize_batch(p, NOW).conflicts) for p in permutations(conflicting)} == {1}
    assert all(normalize_batch(p, NOW).accepted == () for p in permutations(conflicting))


def test_conflict_keeps_three_copies_in_arrival_order():
    a, b, c = candle(close=D("101")), candle(close=D("102")), candle(close=D("103"))
    assert normalize_batch([b, c, a], NOW).conflicts[0].candidates == (b, c, a)


# --- exact-decimal range (review finding 3) ---

def test_values_with_too_many_integer_digits_are_rejected():
    huge = D("1" + "0" * 20)  # 21 integer digits
    valid = candle(open_time_ms=T0 - H, provider_close_time_ms=T0 - 1)
    result = normalize_batch([candle(high=huge, volume=huge), valid], NOW)
    assert R.VALUE_OUT_OF_RANGE in result.rejected[0].reasons
    assert [c.open_time_ms for c in result.accepted] == [T0 - H]  # the valid candle in the same batch is unaffected


def test_values_with_too_many_fractional_digits_are_rejected():
    assert R.VALUE_OUT_OF_RANGE in candle_problems(candle(low=D("0.0000000000000000001")))  # 19 digits
    assert R.VALUE_OUT_OF_RANGE in candle_problems(candle(volume=D("1.0000000000000000001")))
    assert R.VALUE_OUT_OF_RANGE in candle_problems(candle(quote_volume=D("1E-19")))
    assert R.VALUE_OUT_OF_RANGE in candle_problems(candle(high=D("1E+1000")))


def test_values_exactly_at_the_limits_are_accepted():
    most = D("99999999999999999999.999999999999999999")  # 20 integer + 18 fractional digits
    smallest = D("0.000000000000000001")
    c = candle(open=most, high=most, low=most, close=most, volume=smallest, quote_volume=most)
    assert candle_problems(c) == ()
    assert candle_problems(candle(low=D("0.000000000000000001"), open=D("0.000000000000000001"))) == ()


def test_trailing_zeros_do_not_count_as_precision():
    assert candle_problems(candle(volume=D("1.5000000000000000000000"))) == ()


def test_one_out_of_range_candle_does_not_block_the_rest_of_the_batch():
    good = [candle(open_time_ms=T0 - i * H, provider_close_time_ms=T0 - (i - 1) * H - 1) for i in range(1, 4)]
    bad = candle(close=D("1E+500"), high=D("1E+500"))
    result = normalize_batch([*good, bad], NOW)
    assert len(result.accepted) == 3
    assert [r.candle for r in result.rejected] == [bad]


def test_ticker_out_of_range_is_reported():
    assert "value_out_of_range" in ticker_problems(ticker(last_price=D("1E+30")))
    assert "value_out_of_range" in ticker_problems(ticker(volume_24h=D("0.0000000000000000001")))


# --- UTC normalisation (review finding 4) ---

BANGKOK = timezone(timedelta(hours=7))


@pytest.mark.parametrize("make", [
    lambda t: candle(fetched_at=t),
    lambda t: ticker(fetched_at=t),
    lambda t: symbol_info(fetched_at=t),
])
def test_non_utc_timestamps_are_converted_to_utc_keeping_the_instant(make):
    local = datetime(2026, 12, 7, 20, 0, 5, tzinfo=BANGKOK)  # 13:00:05 UTC
    model = make(local)
    assert model.fetched_at == local  # the same instant
    assert model.fetched_at.utcoffset() == timedelta(0)
    assert (model.fetched_at.hour, model.fetched_at.tzinfo) == (13, UTC)
    assert '"fetched_at":"2026-12-07T13:00:05Z"' in model.model_dump_json()


def test_negative_offsets_and_utc_serialize_identically():
    behind = datetime(2026, 12, 7, 8, 0, 5, tzinfo=timezone(timedelta(hours=-5)))
    assert candle(fetched_at=behind).model_dump_json() == candle(fetched_at=FETCHED).model_dump_json()


def test_naive_timestamps_are_still_refused_everywhere():
    naive = datetime(2026, 12, 7, 13)
    for make in (candle, ticker, symbol_info):
        with pytest.raises(ValidationError):
            make(fetched_at=naive)


def test_survivor_choice_compares_instants_not_timezones():
    earlier_in_bangkok = candle(source="b", fetched_at=datetime(2026, 12, 7, 20, 0, 5, tzinfo=BANGKOK))  # 13:00:05Z
    later_in_utc = candle(source="a", fetched_at=datetime(2026, 12, 7, 13, 0, 6, tzinfo=UTC))
    assert normalize_batch([later_in_utc, earlier_in_bangkok], NOW).accepted == (earlier_in_bangkok,)


# --- negative zero (cleanup) ---

def test_negative_zero_becomes_plain_zero():
    c = candle(volume=D("-0"), quote_volume=D("-0.00"))
    assert not c.volume.is_signed() and not c.quote_volume.is_signed()
    assert json.loads(c.model_dump_json())["volume"] == "0"
    assert candle_problems(c) == ()


def test_negative_zero_fix_does_not_round_long_numbers():
    long = D("12345678901234567890.123456789012345678")  # 38 digits, more than Decimal's default 28
    assert candle(volume=long).volume == long
