"""Fill model for OHLCV bars (M5). Pure functions.

Limits of OHLCV: the order of prices inside a bar is unknown. So the model is conservative:
* a limit order fills only when price trades THROUGH it (a mere touch does not fill);
* stops trigger on touch and always pay slippage;
* an order placed at time t can only fill in bars that open at or after t.
"""
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from fractions import Fraction

from tradeplat.core.decimals import ensure_expandable

BPS = Fraction(10_000)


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


def exact_decimal(f: Fraction) -> Decimal:
    """Exact Decimal of a fraction whose denominator is 2^a 5^b (digit tuple: no context, no rounding); a value with no
    finite decimal form is refused rather than rounded."""
    from tradeplat.paper.numeric import NumericError  # numeric imports this module: imported here to avoid a cycle

    d, k = f.denominator, 0
    while (10**k) % d:
        k += 1
        if k > 40:
            raise NumericError("value has no finite decimal form")
    n = f.numerator * (10**k // d)
    return Decimal((int(n < 0), tuple(int(c) for c in str(abs(n))), -k))


def _fraction(x: Decimal) -> Fraction:
    """A Decimal as an exact Fraction; the resource guard runs first (NumericError, fixed text, as everywhere here)."""
    from tradeplat.paper.numeric import NumericError  # numeric imports this module: imported here to avoid a cycle

    try:
        return Fraction(ensure_expandable(x))
    except ValueError:
        raise NumericError("value is outside the resource limits") from None


def _scaled(x: Decimal, factor: Fraction) -> Decimal:
    """x times an exact factor, exactly. A factor of one returns x itself (the exchange passes zero slippage)."""
    return x if factor == 1 else exact_decimal(_fraction(x) * factor)


def fill_price(side: Side, kind: OrderType, level: Decimal | None, bar: Bar, slippage_bps: Decimal) -> Decimal | None:
    """Price the order trades at in `bar`, or None if it does not fill. `level` is the limit/stop/target price.
    Slippage is applied in exact fractions: no Decimal context is read."""
    s = _fraction(slippage_bps) / BPS
    if kind is OrderType.MARKET:
        return _scaled(bar.open, 1 + s if side is Side.BUY else 1 - s)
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
            return _scaled(bar.open, 1 - s)  # gapped through the stop: worse price
        return _scaled(level, 1 - s) if bar.low <= level else None
    raise ValueError(f"unsupported order: {side} {kind}")


def floor_to_step(qty: Fraction, step: Decimal) -> Decimal:
    """qty rounded toward zero to a whole number of `step`, exactly."""
    from tradeplat.paper.numeric import NumericError

    fs = _fraction(step)
    if fs <= 0:
        raise NumericError("quantity step must be positive")
    return exact_decimal(int(qty / fs) * fs)  # int() truncates toward zero, as ROUND_DOWN did


def floor_qty(qty: Decimal, step: Decimal) -> Decimal:
    return floor_to_step(_fraction(qty), step)
