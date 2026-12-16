"""Position sizing for spot, long-only (D-011).

Exact arithmetic (M5-G4-B-D3): every DECISION (the quantity cap, the step and tick tests, the spread test) is made in
Fractions, so it cannot depend on the ambient Decimal context. Decimal values that become evidence (loss per unit, cash
required, notional) are computed with the same expressions as before, but inside a private context that cannot round
(precision sized from the operands, every inexact or rounded result trapped): they equal the exact value, keep the
familiar exponent form, and a value that cannot be produced exactly is refused with fixed text, never rounded."""
from collections.abc import Callable
from decimal import (
    MAX_EMAX,
    MIN_EMIN,
    ROUND_HALF_EVEN,
    Context,
    Decimal,
    DivisionByZero,
    Inexact,
    InvalidOperation,
    Overflow,
    Rounded,
    localcontext,
)
from fractions import Fraction

MAX_EXPONENT = 100  # Fraction(Decimal("1E+999999999")) would try to build a billion-digit integer

BPS = Decimal(10_000)
_BPS = Fraction(10_000)


def _q(x: object) -> Fraction:
    """A Decimal operand as an exact Fraction; floats, ints, NaN, Infinity and absurd exponents are refused."""
    if not isinstance(x, Decimal) or not x.is_finite():
        raise ValueError("invalid numeric operand")
    if not -MAX_EXPONENT <= int(x.as_tuple().exponent) <= MAX_EXPONENT:
        raise ValueError("invalid numeric operand")
    return Fraction(x)


def _positive(x: object) -> Fraction:
    f = _q(x)
    if f <= 0:
        raise ValueError("operand must be positive")
    return f


def _exact(operands: tuple[Decimal, ...], expression: Callable[[], Decimal]) -> Decimal:
    """Evaluate a Decimal expression exactly, whatever the caller's context: refuse instead of rounding."""
    digits = sum(len(x.as_tuple().digits) for x in operands) + 24
    ctx = Context(prec=digits, rounding=ROUND_HALF_EVEN, Emin=MIN_EMIN, Emax=MAX_EMAX, capitals=1, clamp=0,
                  flags=[], traps=[InvalidOperation, DivisionByZero, Overflow, Inexact, Rounded])
    try:
        with localcontext(ctx):
            return expression()
    except (Inexact, Rounded, Overflow):
        raise ValueError("value cannot be represented exactly") from None


def product(a: Decimal, b: Decimal) -> Decimal:
    _q(a), _q(b)
    return _exact((a, b), lambda: a * b)


def on_grid(value: Decimal, step: Decimal) -> bool:
    """True when `value` is a whole multiple of `step` (exact; no Decimal remainder, so no DivisionImpossible)."""
    return (_q(value) / _positive(step)).denominator == 1


def spread_too_wide(bid: Decimal, ask: Decimal, max_spread_bps: Decimal) -> bool:
    """(ask - bid) / mid * 10000 > limit as (ask - bid) * 2 * 10000 > limit * (bid + ask): no division; bid, ask > 0."""
    b, a = _positive(bid), _positive(ask)
    return (a - b) * 2 * _BPS > _q(max_spread_bps) * (b + a)


def floor_to_step(value: Decimal, step: Decimal) -> Decimal:
    """Round `value` toward zero to a whole number of `step`s, exactly."""
    n = int(_q(value) / _positive(step))
    return _exact((step,), lambda: Decimal(n) * step)


def _loss_per_unit(entry: Fraction, stop: Fraction, fee: Fraction, slip: Fraction) -> Fraction:
    return abs(entry - stop) + entry * fee + stop * fee + entry * slip / _BPS


def loss_per_unit(entry: Decimal, stop: Decimal, taker_fee: Decimal, slippage_bps: Decimal) -> Decimal:
    """Quote currency lost per 1 unit bought at `entry` and sold at `stop` (taker fee both ways + entry slippage)."""
    for x in (entry, stop, taker_fee, slippage_bps):
        _q(x)
    return _exact((entry, stop, taker_fee, slippage_bps),
                  lambda: abs(entry - stop) + entry * taker_fee + stop * taker_fee + entry * slippage_bps / BPS)


def max_quantity(risk_budget: Decimal | Fraction, entry: Decimal, stop: Decimal, taker_fee: Decimal,
                 slippage_bps: Decimal, step: Decimal) -> Decimal:
    """The largest whole number of steps whose loss at the stop stays within the budget. A Fraction budget (from
    risk_budget_exact) is used as it is; a Decimal budget is converted exactly."""
    budget = risk_budget if isinstance(risk_budget, Fraction) else _q(risk_budget)
    loss = _loss_per_unit(_q(entry), _q(stop), _q(taker_fee), _q(slippage_bps))
    if loss <= 0:
        raise ValueError("loss per unit must be positive")
    n = int(budget / loss / _positive(step))
    return _exact((step,), lambda: Decimal(n) * step)


def cash_required(qty: Decimal, entry: Decimal, taker_fee: Decimal, slippage_bps: Decimal) -> Decimal:
    """Cash needed to buy `qty` at `entry`, paying the taker fee and worst-case entry slippage."""
    for x in (qty, entry, taker_fee, slippage_bps):
        _q(x)
    return _exact((qty, entry, taker_fee, slippage_bps),
                  lambda: qty * entry * (1 + taker_fee + slippage_bps / BPS))
