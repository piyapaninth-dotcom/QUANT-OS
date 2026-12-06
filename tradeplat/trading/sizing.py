"""Position sizing for spot, long-only (D-011)."""
from decimal import ROUND_DOWN, Decimal

BPS = Decimal(10_000)


def floor_to_step(value: Decimal, step: Decimal) -> Decimal:
    return (value / step).to_integral_value(ROUND_DOWN) * step


def loss_per_unit(entry: Decimal, stop: Decimal, taker_fee: Decimal, slippage_bps: Decimal) -> Decimal:
    """Quote currency lost per 1 unit bought at `entry` and sold at `stop` (taker fee both ways + entry slippage)."""
    return abs(entry - stop) + entry * taker_fee + stop * taker_fee + entry * slippage_bps / BPS


def max_quantity(risk_budget: Decimal, entry: Decimal, stop: Decimal, taker_fee: Decimal,
                 slippage_bps: Decimal, step: Decimal) -> Decimal:
    return floor_to_step(risk_budget / loss_per_unit(entry, stop, taker_fee, slippage_bps), step)


def cash_required(qty: Decimal, entry: Decimal, taker_fee: Decimal, slippage_bps: Decimal) -> Decimal:
    """Cash needed to buy `qty` at `entry`, paying the taker fee and worst-case entry slippage."""
    return qty * entry * (1 + taker_fee + slippage_bps / BPS)
