"""NumericPolicy.check_amount compares the balance bound exactly, whatever the ambient Decimal context (G4-B-C1-P)."""
from decimal import ROUND_CEILING, ROUND_DOWN, ROUND_FLOOR, ROUND_HALF_EVEN, ROUND_UP, Inexact, Rounded, localcontext
from decimal import Decimal as D

import pytest

from tests.test_paper_numeric import _bar, _setup
from tradeplat.paper.fills import Side
from tradeplat.paper.numeric import NumericError, NumericPolicy

Q = D("0.00000001")
LIMIT = D("1000000000000")
POL = NumericPolicy(Q, D("1e9"), D("1e9"), LIMIT)
MODES = (ROUND_UP, ROUND_DOWN, ROUND_HALF_EVEN, ROUND_CEILING, ROUND_FLOOR)
CASES = {"limit": (LIMIT, True), "below": (LIMIT - Q, True), "above": (LIMIT + Q, False),
         "-limit": (-LIMIT, True), "-below": (-(LIMIT - Q), True), "-above": (-(LIMIT + Q), False)}


def verdict(x):
    try:
        POL.check_amount(x, "x")
    except NumericError:
        return False
    return True


@pytest.mark.parametrize("traps", [False, True])
@pytest.mark.parametrize("rounding", MODES)
@pytest.mark.parametrize("prec", [3, 28, 80])
def test_the_balance_bound_verdict_is_the_same_under_every_ambient_context(prec, rounding, traps):
    with localcontext() as ctx:
        ctx.prec, ctx.rounding = prec, rounding
        if traps:
            ctx.traps[Inexact] = ctx.traps[Rounded] = True  # no decimal exception may escape the check
        assert {k: verdict(v) for k, (v, _) in CASES.items()} == {k: ok for k, (_, ok) in CASES.items()}


@pytest.mark.parametrize("bad", [D("NaN"), D("sNaN"), D("Infinity"), D("-Infinity"), 1, 1.5, True, "1", None])
def test_invalid_operands_are_still_numeric_errors(bad):
    for prec in (3, 28):
        with localcontext() as ctx:
            ctx.prec = prec
            with pytest.raises(NumericError):
                POL.check_amount(bad, "x")  # type: ignore[arg-type]


def test_off_grid_and_out_of_range_values_are_still_refused():
    for bad in (D("0.000000001"), D("1.000000001")):  # finer than the quantum
        with pytest.raises(NumericError, match="multiple"):
            POL.check_amount(bad, "x")
    wide = NumericPolicy(D("1e-18"), D("1"), D("1"), D("1000000000"))
    with pytest.raises(NumericError, match="out of bounds"):
        wide.check_amount(D("100000000000000000000.5"), "x")  # 21 integer digits: over the column range and the bound
    assert POL.check_amount(D("12345.67890123"), "x") == D("12345.67890123")


def sale_exceeding_the_bound_by_one_quantum(cfg):
    """An exchange whose last sale would lift cash exactly one quantum above max_balance."""
    from tradeplat.paper.exchange import PaperExchange  # noqa: F401 - the type returned by _setup

    def run(policy):
        ex, _ = _setup(cfg, policy)
        ex.on_bar(_bar(0, "100500", "101000", "99900", "100800"))
        ex.close_position("BTCUSDT", _bar(1, "120000", "121000", "119000", "120500").open_time, action_id="c",
                          actor="x")
        return ex

    ref = run(POL)
    ref.on_bar(_bar(1, "120000", "121000", "119000", "120500", v="100"))
    assert ref.fills[-1].side is Side.SELL
    tight = NumericPolicy(Q, D("10000"), D("10000"), ref.cash - Q)  # the sale lands one quantum over the bound
    assert tight.max_balance >= D("10000")
    return run(tight), ref


@pytest.mark.parametrize(("prec", "rounding"), [(3, ROUND_DOWN), (28, ROUND_HALF_EVEN), (80, ROUND_UP)])
def test_a_sale_over_max_balance_is_refused_halts_and_rolls_back_under_any_context(cfg, prec, rounding):
    ex, _ref = sale_exceeding_the_bound_by_one_quantum(cfg)
    before = ([e.entry_id for e in ex.ledger.entries], list(ex.fills), ex.cash, ex.positions["BTCUSDT"].qty)
    bar = _bar(1, "120000", "121000", "119000", "120500", v="100")
    with localcontext() as ctx:
        ctx.prec, ctx.rounding = prec, rounding
        with pytest.raises(NumericError):  # on_bar rolls the whole bar back, halts the exchange, then re-raises
            ex.on_bar(bar)
    assert ex.halted
    assert ([e.entry_id for e in ex.ledger.entries], list(ex.fills), ex.cash, ex.positions["BTCUSDT"].qty) == before
    events = [e.kind.name for e in ex.risk_events]
    assert events.count("NUMERIC_HALT") == 1
    assert ex.reconcile() == []
    with pytest.raises(NumericError):  # a retry of the same bar fails the same way and duplicates nothing
        ex.on_bar(bar)
    assert ([e.entry_id for e in ex.ledger.entries], list(ex.fills)) == before[:2]
    assert [e.kind.name for e in ex.risk_events] == events
