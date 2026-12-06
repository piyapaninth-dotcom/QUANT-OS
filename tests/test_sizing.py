from decimal import Decimal as D

from tradeplat.trading.sizing import cash_required, floor_to_step, loss_per_unit, max_quantity

FEE, SLIP = D("0.001"), D(5)  # spot taker 0.1%, 5 bps slippage


def test_floor_to_step_never_rounds_up():
    assert floor_to_step(D("0.04349"), D("0.001")) == D("0.043")
    assert floor_to_step(D("5"), D("1")) == D("5")


def test_loss_per_unit_includes_fees_and_slippage():
    # 1000 move + 100000*0.001 buy fee + 99000*0.001 sell fee + 100000*5bps slippage
    assert loss_per_unit(D(100000), D(99000), FEE, SLIP) == D("1249")


def test_max_quantity_respects_budget():
    q = max_quantity(D(50), D(100000), D(99000), FEE, SLIP, D("0.001"))
    assert q == D("0.040")
    assert q * loss_per_unit(D(100000), D(99000), FEE, SLIP) <= D(50)


def test_cash_required_includes_fee_and_slippage():
    # 0.01 BTC at 100000 = 1000 notional; + 0.1% fee (1) + 5 bps slippage (0.5)
    assert cash_required(D("0.01"), D(100000), FEE, SLIP) == D("1001.5")
