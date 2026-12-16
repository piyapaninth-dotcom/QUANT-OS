import random
from decimal import ROUND_DOWN, localcontext
from decimal import Decimal as D
from fractions import Fraction

import pytest

from tradeplat.paper.numeric import NumericError, NumericPolicy
from tradeplat.trading.rules import risk_budget

P = NumericPolicy(D("0.01"), D("1e6"), D("1e5"), D("1e7"))
P8 = NumericPolicy(D("1e-8"), D("1e6"), D("1e5"), D("1e7"))


def test_hand_computed_split_and_final_exit():
    assert P.split_entry_fee(D("1.00"), D("1"), D("3")) == (D("0.33"), D("0.67"))  # 2/3 of 1.00 = 0.6667 -> up 0.67
    assert P.split_entry_fee(D("0.67"), D("1"), D("2")) == (D("0.33"), D("0.34"))  # half of 0.67 = 0.335 -> up 0.34
    assert P.split_entry_fee(D("0.34"), D("1"), D("1")) == (D("0.34"), D("0"))  # full exit takes all
    assert D("0.33") + D("0.33") + D("0.34") == D("1.00")  # 1.00 posted once, fully attributed


def test_boundaries():
    assert P.split_entry_fee(D("0"), D("1"), D("3")) == (D("0"), D("0"))
    assert P.split_entry_fee(D("0.01"), D("1"), D("3")) == (D("0"), D("0.01"))  # tiny pool stays with what is held
    assert P.split_entry_fee(D("5.00"), D("2"), D("2")) == (D("5.00"), D("0"))
    assert P8.split_entry_fee(D("0.00000003"), D("1"), D("3")) == (D("0.00000001"), D("0.00000002"))


@pytest.mark.parametrize(("pool", "out", "held"), [
    ("1.00", "0", "3"), ("1.00", "-1", "3"), ("1.00", "4", "3"), ("1.00", "1", "0"), ("-0.01", "1", "3"),
    ("0.005", "1", "3"), ("1e8", "1", "3")])
def test_invalid_inputs_are_refused(pool, out, held):
    with pytest.raises(NumericError):
        P.split_entry_fee(D(pool), D(out), D(held))


def test_conservation_over_random_partial_exits_and_no_final_dust():
    rng = random.Random(7)  # noqa: S311 - a seeded test generator
    for _ in range(2000):
        q = D(rng.randint(1, 400)) / 1000
        pool = D(rng.randint(0, 100_000)) / 100
        held, left, total_out = q, pool, D(0)
        while held > 0:
            sell = held if rng.random() < 0.3 else D(rng.randint(1, int(held * 1000))) / 1000
            out, left_after = P.split_entry_fee(left, sell, held)
            exact_rem = Fraction(left) * Fraction(held - sell) / Fraction(held)
            assert out + left_after == left and out >= 0 and left_after >= 0
            assert Fraction(left_after) >= exact_rem and Fraction(left_after) - exact_rem < Fraction(1, 100)
            total_out += out
            held, left = held - sell, left_after
        assert left == 0 and total_out == pool  # every posted fee attributed exactly once


def test_result_does_not_depend_on_the_decimal_context():
    base = P.split_entry_fee(D("1.00"), D("1"), D("3"))
    with localcontext() as c:
        c.prec, c.rounding = 3, ROUND_DOWN
        assert P.split_entry_fee(D("1.00"), D("1"), D("3")) == base


def test_risk_budget_matches_the_old_formula_exactly(cfg):
    rng = random.Random(3)  # noqa: S311
    for _ in range(500):
        eq = D(rng.randint(1, 10**9)) / 100
        assert risk_budget(eq, cfg) == eq * cfg.max_risk_per_trade_pct / D(100)
    assert risk_budget(D("10000"), cfg) == D("50")  # 0.5 percent of 10000
