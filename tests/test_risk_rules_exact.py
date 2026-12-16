"""The shared risk rules are exact and independent of the ambient Decimal context (M5-G4-B-D1)."""
import decimal
from decimal import Decimal as D
from decimal import Inexact, Rounded, localcontext
from fractions import Fraction as F
from pathlib import Path

import pytest

from tradeplat.core.config import load_risk_config
from tradeplat.core.schemas import PortfolioSnapshot, Position
from tradeplat.trading.rules import (
    cash_violations,
    exposure_violations,
    loss_limit_violations,
    risk_budget,
    risk_budget_exact,
    stop_risk_violations,
)

ROOT = Path(__file__).resolve().parents[1]
CFG = load_risk_config(ROOT / "config" / "risk.toml")
MODES = [decimal.ROUND_UP, decimal.ROUND_DOWN, decimal.ROUND_HALF_EVEN, decimal.ROUND_CEILING, decimal.ROUND_FLOOR]
CONTEXTS = [(p, m, t) for p in (1, 2, 3, 28, 80) for m in MODES for t in (False, True)]


def pf(equity="10000.123456789", peak="10500.987654321", today="-50.5", week="-90.25",
       positions=(("BTCUSDT", "2500.333333", "-120.777777"),), cash="7000"):
    return PortfolioSnapshot(equity=D(equity), available_cash=D(cash), peak_equity=D(peak),
                             realized_pnl_today=D(today), realized_pnl_week=D(week),
                             positions=[Position(symbol=s, notional=D(n), unrealized_pnl=D(u))
                                        for s, n, u in positions])


def everything(p, notional="1999.999999"):
    budget = risk_budget_exact(p.equity, CFG)
    return (exposure_violations("ETHUSDT", D(notional), p, CFG), loss_limit_violations(p, CFG),
            stop_risk_violations(D("2500.333333"), D("2.500333"), D("0.05"), D("49000.123"), CFG.taker_fee_rate,
                                 risk_budget(p.equity, CFG)),
            cash_violations(D("2000.000001"), D("2000.000001")), budget, risk_budget(p.equity, CFG))


def oracle_exposure(symbol, notional, p):  # written independently, with a division
    eq = F(p.equity)
    pct = lambda x: x / eq * 100  # noqa: E731
    held = [(x.symbol, F(x.notional)) for x in p.positions]
    out = []
    if pct(F(notional)) > F(CFG.max_position_notional_pct):
        out.append("position_notional_too_large")
    if pct(sum((n for _, n in held), F(0)) + F(notional)) > F(CFG.max_total_exposure_pct):
        out.append("total_exposure_too_large")
    if len(held) >= CFG.max_concurrent_positions:
        out.append("max_concurrent_positions")
    if pct(sum((n for s, n in held if s == symbol), F(0)) + F(notional)) > F(CFG.max_symbol_concentration_pct):
        out.append("symbol_concentration_too_high")
    for g in CFG.correlation_groups:
        if symbol in g and pct(sum((n for s, n in held if s in g), F(0)) + F(notional)) > F(
                CFG.max_correlated_exposure_pct):
            out.append("correlated_exposure_too_high")
    return out


def test_every_rule_gives_the_same_result_in_every_context():
    p = pf()
    base = everything(p)
    for prec, mode, traps in CONTEXTS:
        with localcontext() as c:
            c.prec, c.rounding = prec, mode
            if traps:
                c.traps[Inexact] = c.traps[Rounded] = True
            assert everything(p) == base, (prec, mode, traps)


def test_the_two_reported_unsafe_approvals_now_refuse_in_any_context():
    p = pf()
    for prec, mode in ((3, decimal.ROUND_UP), (1, decimal.ROUND_DOWN), (1, decimal.ROUND_HALF_EVEN)):
        with localcontext() as c:
            c.prec, c.rounding = prec, mode
            r = everything(p)
        assert r[0] == oracle_exposure("ETHUSDT", D("1999.999999"), p) and "correlated_exposure_too_high" in r[0]
        assert r[2] == ["stop_risk_exceeds_budget"] and r[1] == []


def test_the_budget_is_exact_never_rounded_and_equal_to_the_fraction():
    for eq in ("10000", "10000.123456789", "3", "0.000000000000000001", "99999999999999999999.999999999999999999"):
        with localcontext() as c:
            c.prec = 3
            d = risk_budget(D(eq), CFG)
        assert F(d) == F(D(eq)) * F(CFG.max_risk_per_trade_pct) / 100 == risk_budget_exact(D(eq), CFG)
    assert risk_budget(D("10000"), CFG) == D("50") and risk_budget(D("10000"), CFG).is_finite()


@pytest.mark.parametrize("eq", ["0", "-1", "NaN", "Infinity"])
def test_a_bad_denominator_or_operand_is_refused_with_fixed_text(eq):
    p = pf().model_copy(update={"equity": D(eq)})  # model_copy skips validation, like a hand-built object
    for call in (lambda: exposure_violations("X", D(1), p, CFG), lambda: loss_limit_violations(p, CFG)):
        with pytest.raises(ValueError, match="^(operand must be positive|invalid numeric operand)$") as e:
            call()
        assert eq not in str(e.value) or eq == "0"
    bad = pf().model_copy(update={"peak_equity": D("0")})
    with pytest.raises(ValueError, match="^operand must be positive$"):
        loss_limit_violations(bad, CFG)


@pytest.mark.parametrize("bad", [1.5, 7, "1", None, D("NaN"), D("sNaN"), D("Infinity")], ids=repr)
def test_non_decimal_and_non_finite_operands_are_refused(bad):
    for call in (lambda: cash_violations(bad, D(1)), lambda: cash_violations(D(1), bad),
                 lambda: stop_risk_violations(bad, D(1), D(1), D(1), D("0.001"), D(1)),
                 lambda: stop_risk_violations(D(1), D(1), D(1), D(1), D("0.001"), bad),
                 lambda: risk_budget(bad, CFG)):
        with pytest.raises(ValueError, match="^invalid numeric operand$"):
            call()


def test_a_budget_with_no_finite_form_in_forty_digits_is_refused_not_rounded():
    tiny = D("1E-39")  # times 0.5 / 100 needs 42 fractional digits
    with pytest.raises(ValueError, match="^value has no finite decimal form$"):
        risk_budget(tiny, CFG)
    assert risk_budget_exact(tiny, CFG) == F(tiny) * F(CFG.max_risk_per_trade_pct) / 100


Q = D("1E-18")


def test_stop_risk_at_the_budget_and_one_quantum_either_side():
    budget = D("50")
    # loss = cost + fees - qty * stop * (1 - fee_rate); choose cost so the loss is exactly the budget
    qty, stop, fee = D("1"), D("100"), D("0.001")
    cost = budget + qty * stop * (1 - fee)
    for delta, expect in ((0, []), (Q, ["stop_risk_exceeds_budget"]), (-Q, [])):
        arg = cost + delta  # built in the default context: only the rule runs in the coarse one
        with localcontext() as c:
            c.prec = 3
            assert stop_risk_violations(arg, D(0), qty, stop, fee, budget) == expect


def test_cash_is_exact_at_the_boundary():
    for delta, expect in ((0, []), (Q, ["insufficient_cash"]), (-Q, [])):
        arg = D("1000") + delta
        with localcontext() as c:
            c.prec = 1
            assert cash_violations(arg, D("1000")) == expect


def test_loss_and_drawdown_trigger_at_equality_and_not_one_quantum_below():
    # daily limit 2 percent: loss 200 of equity 10000 is exactly the limit
    base = dict(equity="10000", peak="10000", week="0", positions=())
    for delta, expect in ((0, True), (Q, True), (-Q, False)):
        p = pf(today=str(D(-200) - delta if delta else "-200"), **base)
        assert ("daily_loss_limit_reached" in loss_limit_violations(p, CFG)) is expect
    # drawdown limit 10 percent: peak 11111.111111111111111111 and equity 10000 differ by exactly 10 percent of the peak
    dd = CFG.max_drawdown_pct
    peak = D(10000) * 100 / (100 - dd)
    assert "max_drawdown_reached" in loss_limit_violations(pf(equity="10000", peak=str(peak), today="0", week="0",
                                                              positions=()), CFG) or peak.as_tuple().exponent < -18
    below = pf(equity="10000", peak="11111", today="0", week="0", positions=())
    assert "max_drawdown_reached" not in loss_limit_violations(below, CFG)


def test_exposure_matches_the_independent_oracle_over_many_inputs():
    for n in ("0.000001", "1", "999.999999", "1000", "2500.333333", "5000", "9999.999999", "123456"):
        for held in ((), (("BTCUSDT", "2500.333333", "0"),), (("ETHUSDT", "1500", "0"), ("BTCUSDT", "800", "0"))):
            p = pf(positions=held)
            for sym in ("BTCUSDT", "ETHUSDT", "SOLUSDT"):
                with localcontext() as c:
                    c.prec = 2
                    got = exposure_violations(sym, D(n), p, CFG)
                assert got == oracle_exposure(sym, D(n), p)


def test_a_symbol_in_two_groups_gets_one_finding_per_group_in_order():
    cfg = CFG.model_copy(update={"correlation_groups": (("ETHUSDT", "BTCUSDT"), ("SOLUSDT",), ("ETHUSDT", "SOLUSDT"))})
    p = pf(positions=())
    got = exposure_violations("ETHUSDT", D("9000"), p, cfg)
    assert got.count("correlated_exposure_too_high") == 2
    assert got == oracle_exposure_groups("ETHUSDT", D("9000"), p, cfg)


def oracle_exposure_groups(symbol, notional, p, cfg):
    eq = F(p.equity)
    out = []
    for n, limit in ((F(notional), cfg.max_position_notional_pct),):
        if n / eq * 100 > F(limit):
            out.append("position_notional_too_large")
    if F(notional) / eq * 100 > F(cfg.max_total_exposure_pct):
        out.append("total_exposure_too_large")
    if F(notional) / eq * 100 > F(cfg.max_symbol_concentration_pct):
        out.append("symbol_concentration_too_high")
    out += ["correlated_exposure_too_high" for g in cfg.correlation_groups if symbol in g
            and F(notional) / eq * 100 > F(cfg.max_correlated_exposure_pct)]
    return out
