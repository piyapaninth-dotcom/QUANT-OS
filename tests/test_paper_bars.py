"""Pure bar validation and identity (M5-G2-B). The exchange does not use these yet."""
import os
import subprocess
import sys
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal as D
from decimal import localcontext

import pytest

from tradeplat.paper.bars import BarConflictError, BarError, BarIdentity, BarOrderError, identify
from tradeplat.paper.fills import Bar

T = datetime(2026, 1, 1, 12, tzinfo=UTC)
H = timedelta(hours=1)


def bar(**kw):
    base = dict(symbol="BTCUSDT", timeframe="1h", open_time=T, close_time=T + H, open=D("100"), high=D("110"),
                low=D("90"), close=D("105"), volume=D("12.5"), closed=True)
    return Bar(**{**base, **kw})


def test_a_valid_bar_gets_the_key_the_exchange_has_always_used():
    b = bar()
    ident = identify(b)
    assert ident.key == b.key == "BTCUSDT:1h:2026-01-01T12:00:00+00:00"  # existing fill and event ids stay valid
    assert len(ident.fingerprint) == 64 and isinstance(ident, BarIdentity)


def test_the_same_instant_in_another_offset_is_the_same_bar():
    plus7 = timezone(timedelta(hours=7))
    other = bar(open_time=T.astimezone(plus7), close_time=(T + H).astimezone(plus7))
    assert other.key != bar().key  # the old key really was offset dependent
    assert identify(other) == identify(bar())


def test_numerically_equal_decimals_agree_and_real_differences_do_not():
    assert identify(bar(open=D("100.00"), volume=D("12.50"))) == identify(bar())
    assert identify(bar(volume=D("0"))).fingerprint == identify(bar(volume=D("0.000"))).fingerprint
    base = identify(bar())
    for change in (dict(open=D("101")), dict(high=D("111")), dict(low=D("89")), dict(close=D("104")),
                   dict(volume=D("12.6"))):
        other = identify(bar(**change))
        assert other.key == base.key and other.fingerprint != base.fingerprint


def test_fixed_vector():  # hashed by hand with hashlib over the sorted compact JSON, not copied from the module
    assert identify(bar()).fingerprint == "9118993142ea579db93d4729bfb1ab53f6346cfd659ffca491d98e2a08f2041a"


def test_fingerprint_is_stable_across_processes_and_hash_seeds():
    code = ("from tests.test_paper_bars import bar; from tradeplat.paper.bars import identify;"
            "print(identify(bar()).fingerprint)")
    cmd = [sys.executable, "-c", code]
    outs = {subprocess.run(cmd, capture_output=True, text=True, check=True,  # noqa: S603
                           env={**os.environ, "PYTHONHASHSEED": seed}).stdout.strip() for seed in ("1", "999")}
    assert outs == {identify(bar()).fingerprint}


def test_decimal_context_does_not_change_the_result():
    expected = identify(bar())
    with localcontext() as ctx:
        ctx.prec, ctx.rounding = 3, "ROUND_UP"
        assert identify(bar()) == expected


@pytest.mark.parametrize("change", [
    dict(open_time=datetime(2026, 1, 1, 12)), dict(close_time=datetime(2026, 1, 1, 13)),  # naive
    dict(open_time="2026-01-01"), dict(close_time=T), dict(close_time=T - H),  # not a time / not after open
    dict(close_time=T + 2 * H), dict(close_time=T + H + timedelta(milliseconds=1)),  # wrong length
    dict(symbol=""), dict(symbol="btcusdt"), dict(symbol="BTC:USDT"), dict(symbol=None), dict(symbol="B" * 33),
    dict(timeframe="2h"), dict(timeframe=""), dict(timeframe=None),
    dict(high=D("99")), dict(low=D("101")), dict(open=D("120")), dict(close=D("80")), dict(high=D("90"), low=D("110")),
    dict(open=D("0")), dict(low=D("0")), dict(close=D("-1")), dict(volume=D("-0.1")),
    dict(open=D("NaN")), dict(high=D("Infinity")), dict(volume=D("NaN")), dict(volume=D("-Infinity")),
    dict(open=D("1E+400")), dict(volume=D("1E+400")),  # not representable
    dict(open=100.0), dict(volume=12.5), dict(close=105), dict(open=True), dict(volume=None), dict(volume="1"),
    dict(closed=False), dict(closed=1), dict(closed=None)])
def test_an_invalid_bar_is_refused_with_a_fixed_message(change):
    with pytest.raises(BarError) as err:
        identify(bar(**change))
    text = str(err.value)
    assert text and not any(str(v) in text for v in change.values() if v not in (None, "", True, 1))


def test_zero_volume_is_a_valid_bar_and_other_timeframes_use_their_exact_length():
    assert identify(bar(volume=D("0"))).key == bar().key
    d1 = bar(timeframe="1d", close_time=T + timedelta(days=1))
    w1 = bar(timeframe="1w", close_time=T + timedelta(days=7))
    assert identify(d1).key.endswith(":1d:2026-01-01T12:00:00+00:00") and identify(w1).key.split(":")[1] == "1w"
    with pytest.raises(BarError):
        identify(bar(timeframe="1d"))  # a 1h length labelled 1d


def test_an_invalid_bar_never_gets_an_identity_so_it_cannot_pass_as_a_replay():
    with pytest.raises(BarError):
        identify(bar(high=D("1")))
    assert identify(bar()).key == identify(bar(volume=D("1"))).key  # same key, different content: the caller compares


def test_identify_does_not_mutate_the_bar():
    b = bar()
    before = repr(b)
    identify(b)
    assert repr(b) == before and replace(b) == b


def test_the_conflict_and_order_contracts_exist_as_value_errors_with_no_behaviour_yet():
    assert issubclass(BarConflictError, ValueError) and issubclass(BarOrderError, ValueError)
    assert not issubclass(BarConflictError, BarError) and not issubclass(BarOrderError, BarError)
