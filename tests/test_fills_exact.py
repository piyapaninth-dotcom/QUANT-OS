"""Fill pricing, quantity flooring and bar capacity are exact whatever the ambient Decimal context (M5-G4-B-C1-F)."""
from datetime import UTC, datetime
from decimal import ROUND_CEILING, ROUND_DOWN, ROUND_FLOOR, ROUND_HALF_EVEN, ROUND_UP, Inexact, Rounded, localcontext
from decimal import Decimal as D
from fractions import Fraction

import pytest

from tradeplat.paper.fills import Bar, OrderType, Side, exact_decimal, fill_price, floor_qty, floor_to_step
from tradeplat.paper.numeric import NumericError

T = datetime(2026, 1, 1, tzinfo=UTC)
MODES = (ROUND_UP, ROUND_DOWN, ROUND_HALF_EVEN, ROUND_CEILING, ROUND_FLOOR)
CONTEXTS = [(p, m, trap) for p in (3, 28, 80) for m in MODES for trap in (False, True)]


def bar(o="100500.12345", h="101000", lo="99900", c="100800", v="12345.678"):
    return Bar("BTCUSDT", "1h", T, T, D(o), D(h), D(lo), D(c), D(v), True)


def context(prec, rounding, trap):
    ctx = localcontext()
    c = ctx.__enter__()
    c.prec, c.rounding = prec, rounding
    if trap:
        c.traps[Inexact] = c.traps[Rounded] = True
    return ctx


@pytest.mark.parametrize(("prec", "rounding", "trap"), CONTEXTS)
def test_prices_and_floors_are_identical_under_every_ambient_context(prec, rounding, trap):
    b = bar()
    expected = {
        "market": D("100500.12345"), "stop": D("99900.55"), "limit": D("100500.12345"),
        "tp": D("101000.5"), "floor": D("123456.789"), "small": D("0.004"), "odd": D("123456.775"),
    }
    ctx = context(prec, rounding, trap)
    try:
        got = {
            "market": fill_price(Side.BUY, OrderType.MARKET, None, b, D(0)),
            "stop": fill_price(Side.SELL, OrderType.STOP_LOSS, D("99900.55"), bar(lo="99000"), D(0)),
            "limit": fill_price(Side.BUY, OrderType.LIMIT, D("100600.1"), b, D(0)),
            "tp": fill_price(Side.SELL, OrderType.TAKE_PROFIT, D("101000.5"), bar(o="101000.5", h="102000"), D(0)),
            "floor": floor_qty(D("123456.789"), D("0.001")),
            "small": floor_qty(D("0.0041"), D("0.001")),
            "odd": floor_qty(D("123456.789"), D("0.025")),  # a step that is not a power of ten
        }
    finally:
        ctx.__exit__(None, None, None)
    assert got == expected


@pytest.mark.parametrize(("prec", "rounding", "trap"), CONTEXTS)
def test_slippage_is_applied_exactly(prec, rounding, trap):
    b = bar(o="100500.12345")
    ctx = context(prec, rounding, trap)
    try:
        buy = fill_price(Side.BUY, OrderType.MARKET, None, b, D(5))  # +5 bps
        sell = fill_price(Side.SELL, OrderType.MARKET, None, b, D(5))
        gap_stop = fill_price(Side.SELL, OrderType.STOP_LOSS, D("100600"), b, D(5))  # gaps through the stop
        touch_stop = fill_price(Side.SELL, OrderType.STOP_LOSS, D("100000"), b, D(5))  # level*(1-s)
    finally:
        ctx.__exit__(None, None, None)
    assert Fraction(buy) == Fraction("100500.12345") * Fraction(10005, 10000)
    assert Fraction(sell) == Fraction("100500.12345") * Fraction(9995, 10000)
    assert Fraction(gap_stop) == Fraction(sell) and Fraction(touch_stop) == Fraction(100000) * Fraction(9995, 10000)


def test_a_price_too_wide_to_hold_exactly_is_refused_not_rounded():
    wide = bar(o="100500.123456789012345678")
    with pytest.raises(NumericError, match="finite decimal form"):  # 50 fractional digits: more than a Decimal price
        fill_price(Side.BUY, OrderType.MARKET, None, wide, D("0.0000000000000000000000000001"))
    assert exact_decimal(Fraction(1, 8)) == D("0.125")
    with pytest.raises(NumericError, match="finite decimal form"):
        exact_decimal(Fraction(1, 3))


def test_invalid_steps_and_inputs_are_fixed_errors():
    for step in (D(0), D("-0.001")):
        with pytest.raises(NumericError, match="quantity step must be positive"):
            floor_qty(D("1"), step)
    with pytest.raises(ValueError, match="needs a price"):
        fill_price(Side.SELL, OrderType.STOP_LOSS, None, bar(), D(0))
    with pytest.raises(ValueError, match="unsupported order"):
        fill_price(Side.SELL, OrderType.LIMIT, D("1"), bar(), D(0))
    assert floor_qty(D("-0.0049"), D("0.001")) == D("-0.004")  # toward zero, as ROUND_DOWN always did


@pytest.mark.parametrize(("prec", "rounding", "trap"), CONTEXTS[:12])
def test_capacity_that_is_not_on_the_step_grid_floors_exactly(prec, rounding, trap):
    capacity = Fraction("12345.678") * Fraction("0.1")  # 1234.5678: not a multiple of the 0.001 step
    ctx = context(prec, rounding, trap)
    try:
        first = floor_to_step(capacity, D("0.001"))
        capacity -= Fraction(first)
        second = floor_to_step(capacity, D("0.001"))  # the 0.0008 left over is below one step
    finally:
        ctx.__exit__(None, None, None)
    assert first == D("1234.567") and second == 0 and capacity == Fraction(8, 10000)
