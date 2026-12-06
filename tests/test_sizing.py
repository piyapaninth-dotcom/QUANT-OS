from decimal import Decimal as D

from tradeplat.core.schemas import Direction
from tradeplat.trading.sizing import floor_to_step, liquidation_price, loss_per_unit, max_quantity


def test_floor_to_step_never_rounds_up():
    assert floor_to_step(D("0.04349"), D("0.001")) == D("0.043")
    assert floor_to_step(D("5"), D("1")) == D("5")


def test_loss_per_unit_includes_fees_and_slippage():
    # 1000 move + 100000*0.0005 + 99000*0.0005 + 100000*5bps
    assert loss_per_unit(D(100000), D(99000), D("0.0005"), D(5)) == D("1149.5")


def test_max_quantity_respects_budget():
    q = max_quantity(D(50), D(100000), D(99000), D("0.0005"), D(5), D("0.001"))
    assert q == D("0.043")
    assert q * loss_per_unit(D(100000), D(99000), D("0.0005"), D(5)) <= D(50)


def test_short_sizing_symmetric():
    assert max_quantity(D(50), D(100000), D(101000), D("0.0005"), D(5), D("0.001")) == D("0.043")


def test_liquidation_price_direction():
    assert liquidation_price(Direction.LONG, D(100), 10, D("0.004")) == D("90.4")
    assert liquidation_price(Direction.SHORT, D(100), 10, D("0.004")) == D("109.6")
