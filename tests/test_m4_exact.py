"""M4 submission arithmetic (spread, sizing, grid tests, cash) is exact and context independent (M5-G4-B-D3)."""
import decimal
from decimal import Decimal as D
from decimal import Inexact, Rounded, localcontext
from fractions import Fraction as F

import pytest

from tests.conftest import NOW, ROOT, proposal_dict
from tradeplat.core.config import TradingMode, load_risk_config
from tradeplat.core.schemas import MarketSnapshot, PortfolioSnapshot, SymbolRules, TradeProposal
from tradeplat.trading.risk import evaluate
from tradeplat.trading.rules import risk_budget_exact
from tradeplat.trading.sizing import (
    cash_required,
    floor_to_step,
    loss_per_unit,
    max_quantity,
    on_grid,
    product,
    spread_too_wide,
)

CFG = load_risk_config(ROOT / "config" / "risk.toml")
MODES = [decimal.ROUND_UP, decimal.ROUND_DOWN, decimal.ROUND_HALF_EVEN, decimal.ROUND_CEILING, decimal.ROUND_FLOOR]
CONTEXTS = [(p, m, t) for p in (1, 2, 3, 28, 80) for m in MODES for t in (False, True)]
FEE, SLIP = CFG.taker_fee_rate, CFG.slippage_bps


def market(bid="99999.9", ask="100000.0", step="0.001", tick="0.1"):
    return MarketSnapshot(symbol="BTCUSDT", bid=D(bid), ask=D(ask), quote_volume_24h=D("1e10"),
                          rules=SymbolRules(tick_size=D(tick), step_size=D(step), min_qty=D(step), max_qty=D(1000),
                                            min_notional=D(10)))


def decide(over=None, mkt=None, equity="10000.123456789"):
    p = TradeProposal(**proposal_dict(**(over or {})))
    pf = PortfolioSnapshot(equity=D(equity), available_cash=D(equity), peak_equity=D(equity),
                           realized_pnl_today=D(0), realized_pnl_week=D(0), positions=[])
    d = evaluate(p, pf, mkt or market(), CFG, mode=list(TradingMode)[0], kill_switch=False, now=NOW)
    return d.model_dump()


CASES = [
    ({}, market(), "10000.123456789"),
    ({"proposed_position_size": "0.041"}, market(step="0.0007"), "10000.123456789"),
    ({}, market(), "123456.789012345"),
    ({"proposed_position_size": "0.0001"}, market(step="0.0001"), "10000"),
    ({}, market(bid="99990.0", ask="100010.0"), "10000"),
]


def under(ctx):
    prec, mode, traps = ctx
    c = localcontext()
    c.__enter__()
    cur = decimal.getcontext()
    cur.prec, cur.rounding = prec, mode
    if traps:
        cur.traps[Inexact] = cur.traps[Rounded] = True
    return c


@pytest.mark.parametrize(("over", "mkt", "equity"), CASES)
def test_the_decision_is_identical_in_every_context(over, mkt, equity):
    base = decide(over, mkt, equity)
    for ctx in CONTEXTS:
        cm = under(ctx)
        try:
            assert decide(over, mkt, equity) == base, ctx
        finally:
            cm.__exit__(None, None, None)


def test_ordinary_evidence_keeps_its_familiar_form():
    d = decide()
    assert (str(d["max_quantity"]), str(d["notional"]), str(d["estimated_loss_at_stop"]), str(d["cash_required"])) == (
        "0.040", "1000.000", "12.490000", "1001.5000000")
    assert decide({"proposed_position_size": "0.041"}, market(step="0.0007"))["violations"][0] == (
        "size_exceeds_risk_budget:0.041>0.0399")


def oracle_lpu(e, s):
    return abs(F(e) - F(s)) + F(e) * F(FEE) + F(s) * F(FEE) + F(e) * F(SLIP) / 10000


@pytest.mark.parametrize("step", ["0.001", "0.0007", "0.025", "1", "0.00000001"])
def test_sizing_matches_an_independent_fraction_oracle_and_is_the_exact_cap(step):
    e, s, eq = D("100000"), D("99000"), D("10000.123456789")
    budget = risk_budget_exact(eq, CFG)
    for ctx in CONTEXTS:
        cm = under(ctx)
        try:
            q = max_quantity(budget, e, s, FEE, SLIP, D(step))
            lpu = loss_per_unit(e, s, FEE, SLIP)
            cash = cash_required(D("0.04"), e, FEE, SLIP)
        finally:
            cm.__exit__(None, None, None)
        assert F(lpu) == oracle_lpu(e, s)
        assert F(cash) == F("0.04") * F(e) * (1 + F(FEE) + F(SLIP) / 10000)
        assert F(q) * oracle_lpu(e, s) <= budget < (F(q) + F(step)) * oracle_lpu(e, s)  # the largest whole steps
        assert F(q) % F(step) == 0


def test_an_exact_budget_is_used_as_it_is_and_a_decimal_budget_converts_exactly():
    e, s, st = D("100000"), D("99000"), D("0.001")
    lpu = oracle_lpu(e, s)
    exact_edge = F(40, 1000) * lpu  # a budget that buys exactly 0.040
    assert max_quantity(exact_edge, e, s, FEE, SLIP, st) == D("0.040")
    assert max_quantity(exact_edge - F(1, 10**18), e, s, FEE, SLIP, st) == D("0.039")
    assert max_quantity(D(50), e, s, FEE, SLIP, st) == max_quantity(F(50), e, s, FEE, SLIP, st)


def test_the_spread_test_triggers_strictly_above_the_limit_in_every_context():
    limit = CFG.max_spread_bps
    bid, ask = (D(20000) - limit), (D(20000) + limit)  # (ask - bid) * 2 * 10000 == limit * (bid + ask)
    above, below = ask + D("1E-18"), ask - D("1E-18")  # built here: only the rule runs in a coarse context
    for ctx in CONTEXTS:
        cm = under(ctx)
        try:
            assert not spread_too_wide(bid, ask, limit)
            assert spread_too_wide(bid, above, limit)
            assert not spread_too_wide(bid, below, limit)
        finally:
            cm.__exit__(None, None, None)


def test_grid_tests_are_exact_and_never_raise_for_large_quotients():
    triple = D("0.0007") * 3
    for ctx in CONTEXTS:
        cm = under(ctx)
        try:
            assert on_grid(D("100000.0"), D("0.1")) and on_grid(D("0.041"), D("0.001"))
            assert not on_grid(D("0.0405"), D("0.001")) and not on_grid(D("0.041"), D("0.0007"))
            assert on_grid(triple, D("0.0007")) and on_grid(D("1E+30"), D("0.00000001"))
        finally:
            cm.__exit__(None, None, None)


def test_floor_to_step_truncates_toward_zero_exactly():
    for ctx in CONTEXTS:
        cm = under(ctx)
        try:
            assert floor_to_step(D("0.04349"), D("0.001")) == D("0.043") and floor_to_step(D("5"), D("1")) == 5
            assert floor_to_step(D("0.0399999999999999999999"), D("0.001")) == D("0.039")
            assert floor_to_step(D("-0.0431"), D("0.001")) == D("-0.043")
            assert floor_to_step(D("0.0004"), D("0.001")) == 0
        finally:
            cm.__exit__(None, None, None)


def test_notional_loss_and_cash_are_exact_products():
    for ctx in CONTEXTS:
        cm = under(ctx)
        try:
            n = product(D("0.0123456789"), D("100000.123456789"))
        finally:
            cm.__exit__(None, None, None)
        assert F(n) == F("0.0123456789") * F("100000.123456789")


@pytest.mark.parametrize("bad", [1.5, 7, "1", None, D("NaN"), D("sNaN"), D("Infinity")], ids=repr)
def test_invalid_operands_are_refused_with_fixed_text(bad):
    for call in (lambda: loss_per_unit(bad, D(1), FEE, SLIP), lambda: cash_required(D(1), bad, FEE, SLIP),
                 lambda: product(bad, D(1)), lambda: on_grid(bad, D(1)), lambda: floor_to_step(bad, D(1)),
                 lambda: spread_too_wide(bad, D(1), D(1)), lambda: max_quantity(D(1), bad, D(1), FEE, SLIP, D(1))):
        with pytest.raises(ValueError, match="^invalid numeric operand$"):
            call()


def test_nonpositive_denominators_are_refused_with_fixed_text():
    with pytest.raises(ValueError, match="^loss per unit must be positive$"):
        max_quantity(D(50), D(100), D(100), D(0), D(0), D("0.001"))  # entry equals stop and no costs
    for step in (D(0), D(-1)):
        with pytest.raises(ValueError, match="^operand must be positive$"):
            floor_to_step(D(1), step)
        with pytest.raises(ValueError, match="^operand must be positive$"):
            on_grid(D(1), step)
    for bid, ask in ((D(0), D(1)), (D(-1), D(1)), (D(1), D(0))):
        with pytest.raises(ValueError, match="^operand must be positive$"):
            spread_too_wide(bid, ask, D(10))


def test_absurd_exponents_are_refused_quickly_instead_of_building_huge_integers():
    for call in (lambda: product(D("1E+999999999"), D(1)), lambda: on_grid(D(1), D("1E-999999999")),
                 lambda: floor_to_step(D("1E+1001"), D(1)), lambda: cash_required(D(1), D("1E-1001"), FEE, SLIP)):
        with pytest.raises(ValueError, match="^numeric operand outside the resource limits$"):
            call()
    assert product(D("1E+100"), D("1E-100")) == 1 and floor_to_step(D("1E+101"), D(1)) == D("1E+101")


def test_the_private_exact_context_traps_instead_of_rounding():
    from tradeplat.trading.sizing import _exact
    with pytest.raises(ValueError, match="^value cannot be represented exactly$"):
        _exact((D(1),), lambda: D(1) / D(3))
    assert _exact((D(1),), lambda: D(1) / D(4)) == D("0.25")


@pytest.mark.parametrize("field", ["proposed_entry", "proposed_stop_loss", "proposed_take_profit"])
def test_each_price_is_checked_against_the_tick_in_every_context(field):
    off = {"proposed_entry": "100000.05", "proposed_stop_loss": "99000.05", "proposed_take_profit": "103000.05"}[field]
    base = decide({field: off})
    assert "price_not_multiple_of_tick" in base["violations"]
    for ctx in CONTEXTS[::7]:
        cm = under(ctx)
        try:
            assert decide({field: off}) == base
        finally:
            cm.__exit__(None, None, None)


def test_a_large_valid_quantity_is_floored_exactly_not_refused():
    big = D("1" + "0" * 40 + ".5")  # a 42 digit quotient: the private context must be sized for it too
    assert floor_to_step(big, D(1)) == D("1" + "0" * 40)
    assert max_quantity(F(10) ** 60, D(2), D(1), D(0), D(0), D(1)) == D(10) ** 60
