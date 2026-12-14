"""Fill model for OHLCV bars (M5). Pure functions.

Limits of OHLCV: the order of prices inside a bar is unknown. So the model is conservative:
* a limit order fills only when price trades THROUGH it (a mere touch does not fill);
* stops trigger on touch and always pay slippage;
* an order placed at time t can only fill in bars that open at or after t.
"""
from dataclasses import dataclass
from datetime import datetime
from decimal import ROUND_DOWN, Decimal
from enum import StrEnum

BPS = Decimal(10_000)


class Side(StrEnum):
    BUY = "BUY"
    SELL = "SELL"


class OrderType(StrEnum):
    MARKET = "MARKET"
    LIMIT = "LIMIT"  # buy limit only (entries); the sell-limit exit is TAKE_PROFIT
    STOP_LOSS = "STOP_LOSS"  # sell stop
    TAKE_PROFIT = "TAKE_PROFIT"  # sell limit


@dataclass(frozen=True)
class Bar:
    symbol: str
    timeframe: str
    open_time: datetime
    close_time: datetime
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal  # base units
    closed: bool

    @property
    def key(self) -> str:
        return f"{self.symbol}:{self.timeframe}:{self.open_time.isoformat()}"


def fill_price(side: Side, kind: OrderType, level: Decimal | None, bar: Bar, slippage_bps: Decimal) -> Decimal | None:
    """Price the order trades at in `bar`, or None if it does not fill. `level` is the limit/stop/target price."""
    s = slippage_bps / BPS
    if kind is OrderType.MARKET:
        return bar.open * (1 + s) if side is Side.BUY else bar.open * (1 - s)
    if level is None:
        raise ValueError(f"{kind} needs a price")
    if kind is OrderType.LIMIT and side is Side.BUY:
        if bar.open < level:
            return bar.open  # gapped below the limit: better price
        return level if bar.low < level else None
    if kind is OrderType.TAKE_PROFIT and side is Side.SELL:
        if bar.open > level:
            return bar.open
        return level if bar.high > level else None
    if kind is OrderType.STOP_LOSS and side is Side.SELL:
        if bar.open <= level:
            return bar.open * (1 - s)  # gapped through the stop: worse price
        return level * (1 - s) if bar.low <= level else None
    raise ValueError(f"unsupported order: {side} {kind}")


def floor_qty(qty: Decimal, step: Decimal) -> Decimal:
    return (qty / step).to_integral_value(ROUND_DOWN) * step


def apply_fill(pos_qty: Decimal, pos_cost: Decimal, side: Side, qty: Decimal, price: Decimal
               ) -> tuple[Decimal, Decimal, Decimal]:
    """Average-cost accounting. Returns (new qty, new cost, cost removed). Closing everything removes the whole
    remaining cost, so no rounding dust is left behind."""
    if side is Side.BUY:
        return pos_qty + qty, pos_cost + qty * price, Decimal(0)
    if qty > pos_qty:
        raise ValueError("sell exceeds position (no shorting)")
    removed = pos_cost if qty == pos_qty else (pos_cost * qty / pos_qty).quantize(Decimal("1e-12"))
    return pos_qty - qty, pos_cost - removed, removed
