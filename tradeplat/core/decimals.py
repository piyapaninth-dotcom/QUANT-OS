"""Exact-decimal limits shared by validation (Milestone 2.0) and the database column type (2.1).

A value fits when it has at most 20 digits before the decimal point and 18 after it, which is what PostgreSQL
NUMERIC(38,18) holds. Trailing zeros carry no information and are not counted, so `1.50000000000000000000` fits
(it is 1.5), while `0.0000000000000000001` (19 fractional digits) does not.
"""
from decimal import Decimal

MAX_INTEGER_DIGITS = 20
MAX_FRACTION_DIGITS = 18


def digit_counts(value: Decimal) -> tuple[int, int]:
    """(digits before the decimal point, digits after it), ignoring trailing zeros. `value` must be finite."""
    _, digits, exponent = value.as_tuple()
    if not isinstance(exponent, int):
        raise ValueError("NaN and Infinity have no digit counts")
    coefficient = list(digits)
    if not any(coefficient):
        return 0, 0  # zero, however it is written
    while coefficient[-1] == 0:
        coefficient.pop()
        exponent += 1
    return max(0, len(coefficient) + exponent), max(0, -exponent)


def fits_exact_decimal(value: Decimal) -> bool:
    if not value.is_finite():
        return False
    integer, fraction = digit_counts(value)
    return integer <= MAX_INTEGER_DIGITS and fraction <= MAX_FRACTION_DIGITS


# Implementation RESOURCE limits, not economic thresholds: Fraction(Decimal("1E+999999999")) or format(..., "f") of
# such a value would build an integer or string of that many digits. These bounds are orders of magnitude beyond
# NUMERIC(38,18) (exponents -18..+20, 38 digits) and every policy maximum, yet cost microseconds. Field-specific
# economic bounds are separate and stay stricter wherever they exist.
MAX_RESOURCE_EXPONENT = 1000
MAX_RESOURCE_DIGITS = 1000


def ensure_expandable(value: object) -> Decimal:
    """Refuse, before anything expands it, a value that is not a finite Decimal of bounded exponent and length.

    Reads the sign/digits/exponent tuple only: no str, no format, no Fraction, no int. Fixed text; the value is never
    echoed. Call this FIRST at every boundary that converts an untrusted Decimal to a Fraction or to text."""
    if not isinstance(value, Decimal) or not value.is_finite():
        raise ValueError("invalid numeric operand")
    _, digits, exponent = value.as_tuple()
    if not isinstance(exponent, int) or abs(exponent) > MAX_RESOURCE_EXPONENT or len(digits) > MAX_RESOURCE_DIGITS:
        raise ValueError("numeric operand outside the resource limits")
    return value


def canonical_text(value: Decimal) -> str:
    """One text form per numeric value: plain notation (never `1E-8`), no trailing zeros, no `-0`.

    `1.50`, `1.5` and `1.500` all give "1.5". The result is at most 40 characters for any value that fits.
    """
    if isinstance(value, Decimal) and not value.is_finite():
        raise ValueError("NaN and Infinity have no text form")
    ensure_expandable(value)  # before format(): a huge exponent would build a huge string
    if value.is_zero():
        return "0"
    text = format(value, "f")
    return text.rstrip("0").rstrip(".") if "." in text else text
