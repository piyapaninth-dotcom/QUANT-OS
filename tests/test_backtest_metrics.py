import math
from decimal import Decimal as D

import pytest

from tradeplat.backtest.metrics import compute

EQ = [D(100), D(110), D(99), D("108.9")]  # returns +10%, -10%, +10%


def test_hand_calculated():
    m = compute(EQ, [D(10), D(-11), D(10)], 365)
    assert m.net_return == D("0.089")
    assert m.max_drawdown == D("0.1")  # 110 -> 99
    assert m.win_rate == D(2) / 3
    assert m.profit_factor == D(20) / 11
    assert m.expectancy == D(3)
    mean, sd = 0.1 / 3, math.sqrt(((0.1 - 0.1 / 3) ** 2 * 2 + (0.1 / 3 + 0.1) ** 2 / 1) / 2)
    assert m.sharpe == pytest.approx(mean / sd * math.sqrt(365))
    dd = math.sqrt(0.01 / 3)
    assert m.sortino == pytest.approx(mean / dd * math.sqrt(365))


def test_edges():
    m = compute([D(100), D(101)], [], 365)
    assert m.win_rate is None and m.profit_factor is None and m.sharpe is None
    assert compute([D(100), D(101)], [D(1)], 365).profit_factor is None
    with pytest.raises(ValueError):
        compute([D(100)], [], 365)
