import math
from decimal import (
    ROUND_CEILING,
    ROUND_DOWN,
    ROUND_FLOOR,
    ROUND_HALF_EVEN,
    ROUND_HALF_UP,
    ROUND_UP,
    Context,
    Inexact,
    Rounded,
    getcontext,
    localcontext,
)
from decimal import Decimal as D

import pytest

from tradeplat.backtest.metrics import compute


def Q(a: int, b: int) -> D:
    """Expected value computed in a private context, so the test itself never touches the ambient one."""
    return Context(prec=28).divide(D(a), D(b))


EQ = [D(100), D(110), D(99), D("108.9")]  # returns +10%, -10%, +10%


def test_hand_calculated():
    m = compute(EQ, [D(10), D(-11), D(10)], 365)
    assert m.net_return == D("0.089")
    assert m.max_drawdown == D("0.1")  # 110 -> 99
    assert m.win_rate == Q(2, 3)
    assert m.profit_factor == Q(20, 11)
    assert m.expectancy == D(3)
    mean, sd = 0.1 / 3, math.sqrt(((0.1 - 0.1 / 3) ** 2 * 2 + (0.1 / 3 + 0.1) ** 2 / 1) / 2)
    assert m.sharpe == pytest.approx(mean / sd * math.sqrt(365))
    cagr = 1.089 ** (365 / 3) - 1  # three periods of a 365-period year
    assert m.calmar == pytest.approx(cagr / 0.1)
    dd = math.sqrt(0.01 / 3)
    assert m.sortino == pytest.approx(mean / dd * math.sqrt(365))


def test_edges():
    m = compute([D(100), D(101)], [], 365)
    assert m.win_rate is None and m.profit_factor is None and m.sharpe is None
    assert compute([D(100), D(101)], [D(1)], 365).profit_factor is None
    with pytest.raises(ValueError):
        compute([D(100)], [], 365)


VEC_EQ = [D(3), D(4), D(2), D("5.5")]
VEC_PNL = [D(1), D(-2), D(-2), D(7)]
CONTEXTS = [(3, ROUND_HALF_EVEN), (5, ROUND_DOWN), (28, ROUND_HALF_UP), (80, ROUND_CEILING), (28, ROUND_FLOOR),
            (10, ROUND_UP)]


def test_hand_calculated_non_terminating_vector():
    m = compute(VEC_EQ, VEC_PNL, 365)
    assert m.net_return == D("0.8333333333333333333333333333")  # 2.5/3 rounded once to 28 digits
    assert m.max_drawdown == D("0.5")  # peak 4 -> 2
    assert m.win_rate == D("0.5") and m.profit_factor == D(2) and m.expectancy == D(1)  # 8 / 4, 4 / 4
    assert compute([D(3), D(4)], [D(1), D(-2), D(-2)], 365).win_rate == D("0.3333333333333333333333333333")


def test_identical_across_contexts_even_with_traps():
    ref = compute(VEC_EQ, VEC_PNL, 365)
    for prec, mode in CONTEXTS:
        for trapped in (False, True):
            with localcontext() as c:
                c.prec, c.rounding = prec, mode
                if trapped:
                    c.traps[Inexact] = c.traps[Rounded] = True
                assert compute(VEC_EQ, VEC_PNL, 365) == ref


def test_caller_context_is_neither_changed_nor_cleaned():
    with localcontext() as c:
        c.prec, c.rounding = 7, ROUND_FLOOR
        c.flags[Inexact] = True  # a flag the caller already had
        before = (c.prec, c.rounding, dict(c.traps), dict(c.flags))
        compute(VEC_EQ, VEC_PNL, 365)
        assert getcontext() is c
        assert (c.prec, c.rounding, dict(c.traps), dict(c.flags)) == before
    with localcontext() as c:  # and it raises none
        compute(VEC_EQ, VEC_PNL, 365)
        assert not c.flags[Inexact] and not c.flags[Rounded]


def test_bad_numbers_refused():
    with pytest.raises(ValueError):
        compute([D(100), D("NaN")], [], 365)
    with pytest.raises(ValueError):
        compute([D(100), D(101)], [D("Infinity")], 365)


def test_non_terminating_drawdown_and_zero_pnl_trade():
    assert compute([D(7), D(3)], [], 365).max_drawdown == Q(4, 7)
    m = compute([D(100), D(101)], [D(0), D(2)], 365)
    assert m.win_rate == D("0.5") and m.expectancy == D(1)  # a break-even trade is not a win


def test_calmar_tells_too_large_apart_from_undefined():
    huge = compute([D(100), D(90), D(200)], [], 8760)  # annualizing a doubling over two hours exceeds a float
    assert huge.calmar is None and huge.calmar_overflow and huge.net_return == 1
    flat = compute([D(100), D(101), D(200)], [], 8760)  # no drawdown: undefined, even though it would overflow too
    assert flat.calmar is None and not flat.calmar_overflow
    plain = compute([D(100), D(90), D(99)], [], 2)  # -1% over one year against a 10% drawdown
    assert plain.calmar == pytest.approx(-0.1) and not plain.calmar_overflow
    # a finite annual return over a tiny drawdown divides to infinity: reported as too large, never as inf
    tiny = compute([D(10**9), D(10**9 - 1), D(16 * 10**8)], [], 2 * 1500)
    assert tiny.calmar is None and tiny.calmar_overflow
