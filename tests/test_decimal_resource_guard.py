"""The shared Decimal resource guard and the guarded canonical text (M5-G4-B-D3-C-B1)."""
import subprocess
import sys
import time
from decimal import ROUND_UP, Inexact, Rounded, localcontext
from decimal import Decimal as D
from pathlib import Path

import pytest

from tradeplat.core.decimals import (
    MAX_RESOURCE_DIGITS,
    MAX_RESOURCE_EXPONENT,
    canonical_text,
    ensure_expandable,
)

ROOT = Path(__file__).resolve().parents[1]


def digits(n, exponent=0):
    return D((0, (1,) * n, exponent))


def test_the_limits_are_documented_resource_limits():
    assert (MAX_RESOURCE_EXPONENT, MAX_RESOURCE_DIGITS) == (1000, 1000)


@pytest.mark.parametrize("ok", [D("1.5"), D("0"), D("-0.0"), D("1E+1000"), D("1E-1000"), D("1.50000000000000000000000"),
                                digits(1000), digits(1000, -1000), D("99999999999999999999.999999999999999999")])
def test_values_inside_the_envelope_are_returned_unchanged(ok):
    assert ensure_expandable(ok) is ok


@pytest.mark.parametrize("bad", [D("1E+1001"), D("1E-1001"), D("1E+999999999"), D("1E-999999999"), digits(1001),
                                 D("Infinity"), D("-Infinity"), D("NaN"), D("sNaN"), 1.5, 7, True, "1", None, b"1"],
                         ids=repr)
def test_values_outside_it_are_refused_with_fixed_text_and_no_echo(bad):
    t0 = time.perf_counter()
    fixed = "^(invalid numeric operand|numeric operand outside the resource limits)$"
    with pytest.raises(ValueError, match=fixed) as e:
        ensure_expandable(bad)
    assert time.perf_counter() - t0 < 1 and "999" not in str(e.value)


def test_the_guard_works_in_any_context():
    for prec in (1, 3, 80):
        with localcontext() as c:
            c.prec, c.rounding = prec, ROUND_UP
            c.traps[Inexact] = c.traps[Rounded] = True
            assert ensure_expandable(digits(1000)) is not None
            with pytest.raises(ValueError, match="resource limits"):
                ensure_expandable(digits(1001))


def run_isolated(code):
    """Dangerous probes run in a subprocess with a hard limit, so a broken guard cannot hang the suite."""
    code = f"import sys\nsys.path.insert(0, {str(ROOT)!r})\n" + code
    return subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, text=True,  # noqa: S603
                          timeout=30, cwd=ROOT)


@pytest.mark.parametrize("value", ["1E+999999999", "1E-999999999", "-1E+999999999", "1E+1001", "1E-1001"])
def test_canonical_text_refuses_a_huge_exponent_quickly_without_building_the_text(value):
    code = ("from decimal import Decimal as D\nfrom tradeplat.core.decimals import canonical_text\n"
            f"try:\n    canonical_text(D('{value}'))\nexcept ValueError as e:\n    print('REFUSED', e)\n")
    t0 = time.perf_counter()
    r = run_isolated(code)
    assert r.returncode == 0 and r.stdout.strip() == "REFUSED numeric operand outside the resource limits", r
    assert time.perf_counter() - t0 < 20 and value not in r.stdout


def test_canonical_text_is_unchanged_for_accepted_values():
    vectors = {"1.50": "1.5", "1.5": "1.5", "100": "100", "1E+3": "1000", "1E-8": "0.00000001", "-0": "0", "0.00": "0",
               "-1.250": "-1.25", "12345678901234567890.123456789012345678": "12345678901234567890.123456789012345678",
               "1.5E+2": "150", "0.1E-5": "0.000001"}
    for text, want in vectors.items():
        for prec in (1, 28, 80):
            with localcontext() as c:
                c.prec = prec
                c.traps[Inexact] = c.traps[Rounded] = True
                assert canonical_text(D(text)) == want, (text, prec)
    assert canonical_text(D("1E+1000")) == "1" + "0" * 1000 and canonical_text(D("1E-1000")) == "0." + "0" * 999 + "1"


def test_canonical_text_keeps_its_existing_errors_for_non_finite_values():
    for bad in ("NaN", "sNaN", "Infinity", "-Infinity"):
        with pytest.raises(ValueError, match="^NaN and Infinity have no text form$"):
            canonical_text(D(bad))
    for bad in (1.5, 7, "1", None):
        with pytest.raises(ValueError, match="^invalid numeric operand$"):
            canonical_text(bad)  # type: ignore[arg-type]


def test_a_long_coefficient_is_refused_before_formatting():
    with pytest.raises(ValueError, match="resource limits"):
        canonical_text(digits(1001, -5))
    assert canonical_text(digits(1000, -1000)).startswith("0.")
