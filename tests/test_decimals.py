from decimal import Decimal as D

import pytest

from tradeplat.core.decimals import MAX_FRACTION_DIGITS, MAX_INTEGER_DIGITS, digit_counts, fits_exact_decimal


def test_limits_match_numeric_38_18():
    assert (MAX_INTEGER_DIGITS, MAX_FRACTION_DIGITS) == (20, 18)


@pytest.mark.parametrize(("text", "counts"), [
    ("0", (0, 0)), ("0.00", (0, 0)), ("-0", (0, 0)), ("0E-30", (0, 0)),
    ("1", (1, 0)), ("100", (3, 0)), ("1E+3", (4, 0)), ("1.5", (1, 1)), ("1.500000", (1, 1)),
    ("0.00000001", (0, 8)), ("1E-8", (0, 8)), ("123.456", (3, 3)), ("-123.456", (3, 3)),
    ("12345678901234567890.123456789012345678", (20, 18)),
    ("1E+1000", (1001, 0)), ("1E-1000", (0, 1000)),
])
def test_digit_counts(text, counts):
    assert digit_counts(D(text)) == counts


@pytest.mark.parametrize(("text", "fits"), [
    ("0", True), ("0.000000000000000001", True), ("0.0000000000000000001", False),
    ("99999999999999999999", True), ("100000000000000000000", False),
    ("99999999999999999999.999999999999999999", True), ("99999999999999999999.9999999999999999991", False),
    ("1.5000000000000000000000000", True), ("1E+1000", False), ("1E-1000", False), ("0E-1000", True),
])
def test_fits(text, fits):
    assert fits_exact_decimal(D(text)) is fits


def test_non_finite_values_never_fit():
    assert not any(fits_exact_decimal(D(x)) for x in ("NaN", "Infinity", "-Infinity"))
    with pytest.raises(ValueError):
        digit_counts(D("NaN"))
