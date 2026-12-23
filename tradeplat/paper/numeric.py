"""Exact arithmetic for the paper exchange (M5-B1-C). No Decimal context is involved: every operand is converted to
an exact Fraction, rounded with integer arithmetic, and converted back exactly. All values come from `NumericPolicy`
(owner-approved configuration); nothing here chooses a precision.

Rounding is always against the trader: buys round up, sells round down, fees round up. The fee quantum equals the
quote quantum, so every cash leg is a multiple of it and every journal entry balances by exact add and subtract.
"""
import hashlib
from dataclasses import dataclass
from decimal import Decimal
from fractions import Fraction
from math import ceil, floor

from tradeplat.core.decimals import canonical_text, ensure_expandable, fits_exact_decimal
from tradeplat.paper.fills import Side

BPS = Fraction(10_000)
RULES = "round-against-trader/v2"  # v1 + entry fees attributed to exits by split_entry_fee (remaining share up)
MAX_UNITS_DIGITS = 28  # ledger sums use Python's default 28-digit context: bounded balances keep them exact


class NumericError(ValueError):
    """A value is invalid, off-grid or out of bounds. Callers fail closed: nothing is stored rounded."""


def exact(x: Decimal) -> Fraction:
    if isinstance(x, bool) or not isinstance(x, Decimal):
        raise NumericError(f"expected Decimal, got {type(x).__name__}")
    if not x.is_finite():
        raise NumericError(f"{x} is not finite")
    try:
        ensure_expandable(x)  # before Fraction(): a huge exponent would build a huge integer
    except ValueError:
        raise NumericError("value is outside the resource limits") from None
    return Fraction(x)


def to_decimal(f: Fraction) -> Decimal:
    """Exact Decimal for a fraction whose denominator is 2^a 5^b; anything else is refused."""
    d, k = f.denominator, 0
    while (10**k) % d:
        k += 1
        if k > 40:
            raise NumericError(f"{f} has no finite decimal form")
    n = f.numerator * (10**k // d)
    return Decimal((int(n < 0), tuple(int(c) for c in str(abs(n))), -k))


def _round(f: Fraction, unit: Fraction, up: bool) -> Fraction:
    return (ceil(f / unit) if up else floor(f / unit)) * unit


def require_multiple(x: Decimal, unit: Decimal, label: str) -> None:
    """x must be a whole number of `unit` (tick or step); works for 0.05, 0.25, 0.0005 ... (no floats)."""
    if exact(x) % exact(unit) != 0:
        raise NumericError(f"{label} {x} is not a multiple of {unit}")


@dataclass(frozen=True)
class NumericPolicy:
    quote_quantum: Decimal  # smallest posting unit for cash, notional and fees; a power of ten, scale <= 18
    max_initial_cash: Decimal
    max_notional: Decimal  # largest single fill value
    max_balance: Decimal  # largest absolute value any account balance may reach

    def __post_init__(self) -> None:
        q = exact(self.quote_quantum)
        k = 0
        while Fraction(1, 10**k) != q:
            k += 1
            if k > 18:
                raise NumericError("quote_quantum must be 10^-k with 0 <= k <= 18")
        for name in ("max_initial_cash", "max_notional", "max_balance"):
            v = getattr(self, name)
            if exact(v) <= 0 or not fits_exact_decimal(v) or exact(v) % q != 0:
                raise NumericError(f"{name} must be positive, a multiple of the quantum and fit NUMERIC(38,18)")
        if not self.max_initial_cash <= self.max_balance or not self.max_notional <= self.max_balance:
            raise NumericError("max_balance must cover max_initial_cash and max_notional")
        if exact(self.max_balance) / q >= 10**MAX_UNITS_DIGITS:
            raise NumericError("max_balance is too large for exact 28-digit ledger sums")

    @property
    def fingerprint(self) -> str:
        """Stable identity of everything that changes accounting results. Bump RULES when a rounding rule changes."""
        text = "|".join((RULES, *(canonical_text(x) for x in (self.quote_quantum, self.max_initial_cash,
                                                              self.max_notional, self.max_balance))))
        return hashlib.sha256(text.encode()).hexdigest()

    @property
    def _q(self) -> Fraction:
        return exact(self.quote_quantum)

    def check_amount(self, x: Decimal, label: str) -> Decimal:
        """A posted amount: on the quantum grid, within max_balance and the database range."""
        fx = exact(x)  # Fraction: the bound is compared exactly (Decimal abs() would round under the ambient context)
        if fx % self._q != 0:
            raise NumericError(f"{label} {x} is not a multiple of {self.quote_quantum}")
        if abs(fx) > exact(self.max_balance) or not fits_exact_decimal(x):
            raise NumericError(f"{label} {x} is out of bounds")
        return x

    def check_initial_cash(self, x: Decimal) -> None:
        self.check_amount(x, "initial cash")
        if x <= 0 or x > self.max_initial_cash:
            raise NumericError(f"initial cash {x} must be in (0, {self.max_initial_cash}]")

    def fill_price(self, side: Side, raw: Decimal, slippage_bps: Decimal, tick: Decimal, slips: bool) -> Decimal:
        """Execution price: slippage (when the order type pays it) against the trader, then rounded to the tick."""
        f = exact(raw)
        if slips:
            f *= (1 + exact(slippage_bps) / BPS) if side is Side.BUY else (1 - exact(slippage_bps) / BPS)
        price = to_decimal(_round(f, exact(tick), up=side is Side.BUY))
        if price <= 0:
            raise NumericError("execution price must be positive")
        return price

    def gross(self, side: Side, qty: Decimal, price: Decimal) -> Decimal:
        """qty x price on the quantum grid: buys round up, sells round down."""
        g = to_decimal(_round(exact(qty) * exact(price), self._q, up=side is Side.BUY))
        if g > self.max_notional:
            raise NumericError(f"fill value {g} exceeds max_notional {self.max_notional}")
        return self.check_amount(g, "gross")

    def fee(self, gross: Decimal, rate: Decimal) -> Decimal:
        return self.check_amount(to_decimal(_round(exact(gross) * exact(rate), self._q, up=True)), "fee")

    def split_entry_fee(self, pool: Decimal, qty_exited: Decimal, qty_before: Decimal) -> tuple[Decimal, Decimal]:
        """Attribute the entry fees still held with a position when part of it is sold: (share for the exited
        quantity, share that stays). Attribution only: nothing is posted to the ledger. The remaining share is the exact
        proportion rounded UP to the quote quantum (never understates what the held part carries); the exited share
        is the difference, so the two always add up to the pool. A full exit takes the whole pool (no dust)."""
        self.check_amount(pool, "fee pool")
        if pool < 0:
            raise NumericError("fee pool cannot be negative")
        if not 0 < exact(qty_exited) <= exact(qty_before):
            raise NumericError("exited quantity must be positive and at most the quantity held")
        if qty_exited == qty_before:
            return pool, Decimal(0)
        held = _round(exact(pool) * (exact(qty_before) - exact(qty_exited)) / exact(qty_before), self._q, up=True)
        remaining = to_decimal(min(exact(pool), held))
        return to_decimal(exact(pool) - exact(remaining)), remaining

    def removed_cost(self, cost: Decimal, qty_sold: Decimal, pos_qty: Decimal) -> Decimal:
        """Cost leaving the position for a sale. Exact integer-ratio, rounded up and capped; the full exit takes all
        that remains, so the sum of removed cost over a position's life equals its posted entry cost."""
        if qty_sold > pos_qty:
            raise NumericError("sell exceeds position (no shorting)")
        if qty_sold == pos_qty:
            return cost
        part = _round(exact(cost) * exact(qty_sold) / exact(pos_qty), self._q, up=True)
        return min(cost, to_decimal(part))
