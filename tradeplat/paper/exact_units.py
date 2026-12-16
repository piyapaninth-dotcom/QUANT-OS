"""Exact arithmetic on posted amounts (M5-G4-B-C1): integer counts of 10^-18, built from the Decimal digit tuple.

No Decimal context is read, nothing is rounded and no limit is applied beyond the NUMERIC(38,18) operand contract (20
integer and 18 fractional digits per operand), so ambient precision and rounding mode cannot change a sum. Totals are
unbounded exact integers; the caller decides which economic bound applies to a result. Fixed-text errors only."""
from collections.abc import Iterable
from decimal import Decimal

from tradeplat.core.decimals import ensure_expandable, fits_exact_decimal

SCALE = 18  # fractional digits of NUMERIC(38,18)


class ExactArithmeticError(ValueError):
    """An operand is not an exact, representable Decimal. Fixed text: nothing offered is echoed."""


def to_units(x: object) -> int:
    """A posted amount as an exact integer count of 10^-18."""
    if type(x) is not Decimal or not x.is_finite():
        raise ExactArithmeticError("invalid amount")
    try:
        ensure_expandable(x)  # before any power of ten: fits_exact_decimal accepts a zero of ANY exponent
    except ValueError:
        raise ExactArithmeticError("invalid amount") from None
    if not x:
        return 0  # zero, however written: no power of ten is needed
    if not fits_exact_decimal(x):
        raise ExactArithmeticError("invalid amount")
    sign, digits, exponent = x.as_tuple()
    n: int = int("".join(map(str, digits)))  # an integer: exact, no context
    shift = int(exponent) + SCALE
    if shift >= 0:
        n *= 10 ** shift
    else:  # fits_exact_decimal guarantees the dropped digits are zeros
        n, rest = divmod(n, 10 ** -shift)
        if rest:
            raise ExactArithmeticError("invalid amount")
    return int(-n if sign else n)


def from_units(units: int) -> Decimal:
    """Exact Decimal of an integer count of 10^-18 (digit tuple: no context, no rounding; trailing zeros trimmed)."""
    exponent = -SCALE
    n = abs(units)
    while exponent < 0 and n % 10 == 0:
        n //= 10
        exponent += 1
    return Decimal((1 if units < 0 else 0, tuple(int(c) for c in str(n)), exponent))


def add(*xs: Decimal) -> Decimal:
    return from_units(sum((to_units(x) for x in xs), 0))


def sub(a: Decimal, b: Decimal) -> Decimal:
    return from_units(to_units(a) - to_units(b))


def total(xs: Iterable[Decimal]) -> Decimal:
    return from_units(sum((to_units(x) for x in xs), 0))
