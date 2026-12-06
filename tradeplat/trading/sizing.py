"""Position sizing for linear USDT-M perpetuals. Leverage does not appear: it changes margin, not loss."""
from decimal import ROUND_DOWN, Decimal

from tradeplat.core.schemas import Direction

BPS = Decimal(10_000)


def floor_to_step(value: Decimal, step: Decimal) -> Decimal:
    return (value / step).to_integral_value(ROUND_DOWN) * step


def loss_per_unit(entry: Decimal, stop: Decimal, taker_fee: Decimal, slippage_bps: Decimal) -> Decimal:
    """USDT lost per 1 contract unit if entered at `entry` and stopped at `stop` (taker both ways)."""
    return abs(entry - stop) + entry * taker_fee + stop * taker_fee + entry * slippage_bps / BPS


def max_quantity(risk_budget: Decimal, entry: Decimal, stop: Decimal, taker_fee: Decimal,
                 slippage_bps: Decimal, step: Decimal) -> Decimal:
    return floor_to_step(risk_budget / loss_per_unit(entry, stop, taker_fee, slippage_bps), step)


def liquidation_price(direction: Direction, entry: Decimal, leverage: int, mmr: Decimal) -> Decimal:
    # shortcut: isolated-margin, single-bracket approximation; use exchange-reported liq price for live positions (Phase 7).
    inv = Decimal(1) / Decimal(leverage)
    return entry * (1 - inv + mmr) if direction == Direction.LONG else entry * (1 + inv - mmr)
