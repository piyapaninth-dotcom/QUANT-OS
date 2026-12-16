# ruff: noqa: E501, S311  (vector tables read better on one line; seeded random is deliberate, never cryptographic)
"""The independent oracle (tests/exact_oracle.py): hand-computed vectors first, then context independence, then
seeded comparison with production (M5-G4-B-D4-B1). The oracle is never adjusted to match production."""
import random
from decimal import (
    ROUND_CEILING,
    ROUND_DOWN,
    ROUND_FLOOR,
    ROUND_HALF_EVEN,
    ROUND_UP,
    Inexact,
    Rounded,
    getcontext,
    localcontext,
)
from decimal import Decimal as D
from fractions import Fraction as F

from tests import exact_oracle as O
from tests.test_paper_numeric import POL
from tradeplat.core.schemas import PortfolioSnapshot, Position
from tradeplat.paper.fills import Side
from tradeplat.trading import rules, sizing

Q = F(1, 100)


# ---- hand-computed vectors (arithmetic done on paper, written as literals) ----------------------------------------
def test_risk_budget():
    assert O.risk_budget(F(10000), F("0.5")) == 50
    assert O.risk_budget(F("12345.67"), F("0.25")) == F("30.864175")


def test_loss_per_unit_and_max_quantity_with_a_non_decimal_step():
    lpu = O.loss_per_unit(F(100), F(95), F("0.001"), F(5))
    assert lpu == F("5.245")  # 5 + 0.1 + 0.095 + 0.05
    assert O.max_quantity(F(50), F(100), F(95), F("0.001"), F(5), F("0.3")) == F("9.3")  # 31 steps of 0.3 (31.77)
    assert O.max_quantity(F("48.7785"), F(100), F(95), F("0.001"), F(5), F("0.3")) == F("9.3")  # exactly 31 steps
    assert O.max_quantity(F("48.7784"), F(100), F(95), F("0.001"), F(5), F("0.3")) == F("9.0")  # one hair less: 30
    assert O.max_quantity(F(50), F(100), F(100), F(0), F(0), F(1)) is None  # no loss per unit


def test_cash_required():
    assert O.cash_required(F(2), F(100), F("0.001"), F(5)) == F("200.3")  # 200 * 1.0015


def test_spread_boundary_is_strict():
    assert not O.spread_too_wide(F(99), F(101), F(200))  # exactly 200 bps
    assert O.spread_too_wide(F(99), F(101), F("199.99"))


def test_cash_boundary_is_strict():
    assert not O.insufficient_cash(F("200.3"), F("200.3")) and O.insufficient_cash(F("200.30000001"), F("200.3"))


LIM = dict(position_pct=F(10), total_pct=F(30), symbol_pct=F(15), correlated_pct=F(20), max_positions=3)


def test_exposure_boundaries_and_correlated_groups():
    g = [{"A", "B"}]
    assert O.exposure_codes("A", F(100), F(1000), [], groups=g, **LIM) == []  # exactly 10%: not over
    assert O.exposure_codes("A", F("100.01"), F(1000), [], groups=g, **LIM) == ["position_notional_too_large"]
    # group A,B: held B 100 + new A 100 = 20% exactly: not over; one more cent: over (position also 10.001% > 10)
    assert O.exposure_codes("A", F(100), F(1000), [("B", F(100))], groups=g, **LIM) == []
    assert O.exposure_codes("A", F(100), F(1000), [("B", F("100.01"))], groups=g, **LIM) == ["correlated_exposure_too_high"]
    # three held positions: the fourth is refused (>= max), nothing else
    assert O.exposure_codes("A", F(10), F(1000), [("C", F(1)), ("D", F(1)), ("E", F(1))], groups=g, **LIM) == [
        "max_concurrent_positions"]
    # symbol concentration: held A 50 + new 100 = 15% exactly; one cent more is over
    assert O.exposure_codes("A", F(100), F(1000), [("A", F(50))], groups=[], **LIM) == []
    assert O.exposure_codes("A", F(100), F(1000), [("A", F("50.01"))], groups=[], **LIM) == ["symbol_concentration_too_high"]


LOSS = dict(daily_pct=F(2), weekly_pct=F(5), drawdown_pct=F(10))


def test_daily_weekly_loss_and_drawdown_are_inclusive():
    assert O.loss_codes(F(1000), F(1000), F(-20), F(0), F(0), **LOSS) == ["daily_loss_limit_reached"]  # exactly 2%
    assert O.loss_codes(F(1000), F(1000), F("-19.99"), F(0), F(0), **LOSS) == []
    assert O.loss_codes(F(1000), F(1000), F(0), F(-30), F(-20), **LOSS) == ["daily_loss_limit_reached",
                                                                          "weekly_loss_limit_reached"]  # unrealized counts
    assert O.loss_codes(F(900), F(1000), F(0), F(0), F(0), **LOSS) == ["max_drawdown_reached"]  # exactly 10%
    assert O.loss_codes(F("900.01"), F(1000), F(0), F(0), F(0), **LOSS) == []


def test_reservation_thirds_and_quote_grid_free_cash():
    third = O.reservation(F(100), F(1), F(3))
    assert third == F(100, 3) and 3 * third == 100  # three shares make the whole, none rounded alone
    assert O.free_cash(F("100.005"), F(0), Q) == F("100.00")  # rounded DOWN to the quantum
    assert O.free_cash(F(50), F(60), Q) == 0  # never negative
    assert O.free_cash(F("100.00"), F(0), Q) == 100  # a whole quantum is kept


def test_stop_risk_boundary_is_strict():
    # loss = 1000 + 1 - 10 * 95 * 0.999 = 1001 - 949.05 = 51.95
    assert not O.stop_risk_exceeds(F(1000), F(1), F(10), F(95), F("0.001"), F("51.95"))
    assert O.stop_risk_exceeds(F(1000), F(1), F(10), F(95), F("0.001"), F("51.9499"))


def test_fill_gross_fee_and_price_vectors():
    q8 = F(1, 10**8)
    px = O.fill_price("BUY", F("100000.12345678"), F(5), q8)
    assert px == F("100050.12351851")  # 100050.123518519... rounded UP to the tick would be ...852
    # qty 0.00123457 x 100050.12351851 = 123.5188809922468907 exactly; UP at 1e-8 gives 123.51888100 (= 123.518881)
    gross = O.gross("BUY", F("0.00123457"), px, q8)
    assert gross == F("123.518881") and O.fee(gross, F("0.001"), q8) == F("0.12351889")
    px2 = O.fill_price("SELL", F("101000.5"), F(5), q8)
    assert px2 == F("100949.99975") and O.gross("SELL", F("0.0005"), px2, q8) == F("50.47499987")
    assert O.fill_price("BUY", F(100), F(5), F(1, 100), slips=False) == 100  # a stop or limit fill pays no slippage


def test_entry_fee_allocation_and_cost_removal():
    assert O.split_entry_fee(F(1), F(1), F(3), Q) == (F("0.33"), F("0.67"))  # the staying share rounds UP
    assert O.split_entry_fee(F("0.01"), F(1), F(3), Q) == (0, F("0.01"))  # tiny pool: it all stays
    assert O.split_entry_fee(F("0.77"), F(3), F(3), Q) == (F("0.77"), 0)  # a full exit takes the pool, no dust
    assert O.removed_cost(F(100), F(1), F(3), Q) == F("33.34")  # 33.333.. rounded UP
    assert O.removed_cost(F(100), F(3), F(3), Q) == 100
    assert O.removed_cost(F("0.01"), F(2), F(3), Q) == F("0.01")  # capped at the cost


def test_gross_realized_pnl_and_lifecycle_net_loss_are_different_figures():
    assert O.gross_realized_pnl(F("50.47499987"), F("50.02506177")) == F("0.4499381")
    # entry 1000 + fee 1 paid; exit gross 950 less fee 0.95 received: net loss 51.95, but the gross P&L is -50
    assert O.lifecycle_net_loss([(F(1000), F(1))], [(F(950), F("0.95"))]) == F("51.95")
    assert O.gross_realized_pnl(F(950), F(1000)) == -50


# ---- context independence ---------------------------------------------------------------------------------------
MODES = [ROUND_UP, ROUND_DOWN, ROUND_HALF_EVEN, ROUND_CEILING, ROUND_FLOOR]
CONTEXTS = [(p, m, t) for p in (1, 3, 28, 80) for m in MODES for t in (False, True)]


def _oracle_results():
    return (O.max_quantity(F("48.7785"), F(100), F(95), F("0.001"), F(5), F("0.3")), O.cash_required(F(2), F(100), F("0.001"), F(5)),
            O.exposure_codes("A", F(100), F(1000), [("B", F("100.01"))], groups=[{"A", "B"}], **LIM),
            O.loss_codes(F(900), F(1000), F(-20), F(-30), F(0), **LOSS), O.free_cash(F("100.005"), F(0), Q),
            O.split_entry_fee(F(1), F(1), F(3), Q), O.removed_cost(F(100), F(1), F(3), Q))


def test_the_oracle_ignores_and_never_touches_the_ambient_context():
    ref = _oracle_results()
    for prec, mode, traps in CONTEXTS:
        with localcontext() as c:
            c.prec, c.rounding = prec, mode
            if traps:
                c.traps[Inexact] = c.traps[Rounded] = True
            before = (c.prec, c.rounding, dict(c.traps))
            assert _oracle_results() == ref
            assert (c.prec, c.rounding, dict(c.traps)) == before and not c.flags[Inexact] and not c.flags[Rounded]
    assert getcontext().prec == 28


# ---- seeded comparison with production (never weakens the oracle) -------------------------------------------------
def dec(rng, lo, hi, scale):
    return D(rng.randint(lo, hi)).scaleb(-scale)


def fr(x: D) -> F:
    return F(str(x))


def test_sizing_and_budget_agree_with_the_oracle_on_seeded_cases(cfg):
    rng = random.Random(20260101)
    for _ in range(300):
        entry, stop = dec(rng, 100, 10**7, 2), dec(rng, 100, 10**7, 2)
        fee, slip, step = dec(rng, 0, 30, 4), dec(rng, 0, 50, 0), dec(rng, 1, 500, 4)
        equity, pct = dec(rng, 1000, 10**7, 2), dec(rng, 1, 100, 2)
        qty = dec(rng, 1, 10**5, 4)
        o_budget = O.risk_budget(fr(equity), fr(pct))
        assert rules.risk_budget_exact(equity, cfg.model_copy(update={"max_risk_per_trade_pct": pct})) == o_budget
        o_max = O.max_quantity(o_budget, fr(entry), fr(stop), fr(fee), fr(slip), fr(step))
        if o_max is None:
            continue
        assert fr(sizing.max_quantity(o_budget, entry, stop, fee, slip, step)) == o_max
        assert fr(sizing.loss_per_unit(entry, stop, fee, slip)) == O.loss_per_unit(fr(entry), fr(stop), fr(fee), fr(slip))
        assert fr(sizing.cash_required(qty, entry, fee, slip)) == O.cash_required(fr(qty), fr(entry), fr(fee), fr(slip))


def exact_decimal(f: F, digits: int = 12) -> D | None:
    """The Decimal equal to `f` when it has at most `digits` fractional digits, else None (no rounding, ever)."""
    n = f * 10**digits
    return D(n.numerator).scaleb(-digits) if n.denominator == 1 else None


def test_spread_cash_and_stop_risk_agree_with_the_oracle_on_seeded_cases():
    rng = random.Random(7)
    on_boundary = 0
    for _ in range(600):
        total = rng.choice([200, 250, 400, 500, 800, 1000, 2000, 2500, 4000, 5000, 10000, 20000, 100000])  # bid + ask
        lo = rng.randint(total // 2 - total // 40 - 1, total // 2)  # a narrow spread, so the edge is a sensible number
        bid, ask = D(lo), D(total - lo)  # whole numbers: the spread in bps is then a finite decimal
        limit = dec(rng, 0, 400, 2)
        assert sizing.spread_too_wide(bid, ask, limit) == O.spread_too_wide(fr(bid), fr(ask), fr(limit))
        edge = (fr(ask) - fr(bid)) / ((fr(ask) + fr(bid)) / 2) * 10_000
        at = exact_decimal(edge)
        if at is not None and at > 0:  # the limit equals the spread exactly: strict comparison, so NOT too wide
            on_boundary += 1
            assert not sizing.spread_too_wide(bid, ask, at) and not O.spread_too_wide(fr(bid), fr(ask), fr(at))
            below = at - D("0.000000000001")
            assert sizing.spread_too_wide(bid, ask, below) and O.spread_too_wide(fr(bid), fr(ask), fr(below))
        a, b = dec(rng, 1, 10**8, 2), dec(rng, 0, 10**5, 2)
        assert bool(rules.cash_violations(a, b)) == O.insufficient_cash(fr(a), fr(b))
        assert not rules.cash_violations(a, a) and rules.cash_violations(a + D("0.01"), a)
    assert on_boundary > 20  # the boundary is really exercised, not just the easy cases


def test_stop_risk_agrees_with_the_oracle_exactly_on_and_around_the_boundary():
    rng = random.Random(11)
    hits = 0
    for _ in range(500):
        cost, fees, qty = dec(rng, 1, 10**8, 2), dec(rng, 0, 10**4, 2), dec(rng, 1, 10**5, 3)
        stop, rate = dec(rng, 1, 10**6, 2), dec(rng, 0, 30, 4)
        loss = (fr(cost) + fr(fees)) - fr(qty) * fr(stop) * (1 - fr(rate))
        at = exact_decimal(loss)
        if at is None or at <= 0:
            continue
        hits += 1
        for budget, over in ((at, False), (at - D("0.000000000001"), True), (at + D("0.000000000001"), False)):
            assert bool(rules.stop_risk_violations(cost, fees, qty, stop, rate, budget)) is over
            assert O.stop_risk_exceeds(fr(cost), fr(fees), fr(qty), fr(stop), fr(rate), fr(budget)) is over
    assert hits > 100


def test_production_agrees_with_the_hand_computed_fill_vectors():
    px = POL.fill_price(Side.BUY, D("100000.12345678"), D(5), D("1e-8"), True)
    g = POL.gross(Side.BUY, D("0.00123457"), px)  # exact product 123.5188809922468907, rounded UP
    assert (px, g, POL.fee(g, D("0.001"))) == (D("100050.12351851"), D("123.518881"), D("0.12351889"))
    assert POL.gross(Side.SELL, D("0.0005"), D("100949.99975")) == D("50.47499987")
    assert POL.split_entry_fee(D(1), D(1), D(3)) == (D("0.33333333"), D("0.66666667"))  # stays 0.666..67 UP
    assert POL.removed_cost(D(100), D(1), D(3)) == D("33.33333334")  # 33.3333... rounded UP at 1e-8


def test_production_agrees_with_the_hand_computed_boundary_vectors(cfg):
    assert not sizing.spread_too_wide(D(99), D(101), D(200)) and sizing.spread_too_wide(D(99), D(101), D("199.99"))
    assert sizing.max_quantity(D("48.7785"), D(100), D(95), D("0.001"), D(5), D("0.3")) == D("9.3")
    assert sizing.max_quantity(D("48.7784"), D(100), D(95), D("0.001"), D(5), D("0.3")) == D("9.0")
    assert sizing.cash_required(D(2), D(100), D("0.001"), D(5)) == D("200.3")
    assert not rules.stop_risk_violations(D(1000), D(1), D(10), D(95), D("0.001"), D("51.95"))
    assert rules.stop_risk_violations(D(1000), D(1), D(10), D(95), D("0.001"), D("51.9499"))
    small = cfg.model_copy(update={"max_position_notional_pct": D(10), "max_daily_loss_pct": D(2),
                                   "max_drawdown_pct": D(10)})
    pf = PortfolioSnapshot(equity=D(1000), available_cash=D(0), peak_equity=D(1000), realized_pnl_today=D(-20),
                           realized_pnl_week=D(0))
    assert rules.exposure_violations("A", D(100), pf, small) == [] and rules.exposure_violations(
        "A", D("100.01"), pf, small) == ["position_notional_too_large"]
    assert rules.loss_limit_violations(pf, small) == ["daily_loss_limit_reached"]  # exactly 2%: inclusive
    pf2 = pf.model_copy(update={"equity": D(900), "realized_pnl_today": D(0)})
    assert rules.loss_limit_violations(pf2, small) == ["max_drawdown_reached"]  # exactly 10%: inclusive
    assert rules.loss_limit_violations(pf2.model_copy(update={"equity": D("900.01")}), small) == []


def test_exposure_and_loss_codes_agree_with_the_oracle_on_seeded_cases(cfg):
    rng = random.Random(99)
    syms = ["BTCUSDT", "ETHUSDT", "ADAUSDT", "SOLUSDT"]
    groups = [set(g) for g in cfg.correlation_groups]
    for _ in range(400):
        equity = dec(rng, 1000, 10**6, 2)
        peak = equity + dec(rng, 0, 20000, 2)
        held = [(s, dec(rng, 0, 40000, 2)) for s in rng.sample(syms, rng.randint(0, 3))]
        new = dec(rng, 1, 60000, 2)
        sym = rng.choice(syms)
        unreal = dec(rng, 0, 30000, 2) * rng.choice([-1, 1])
        today, week = dec(rng, 0, 30000, 2) * rng.choice([-1, 1]), dec(rng, 0, 60000, 2) * rng.choice([-1, 1])
        pf = PortfolioSnapshot(equity=equity, available_cash=D(0), peak_equity=peak, realized_pnl_today=today,
                               realized_pnl_week=week, positions=[Position(symbol=s, notional=n, unrealized_pnl=unreal / len(held))
                                                                  for s, n in held] if held else [])
        got = rules.exposure_violations(sym, new, pf, cfg)
        want = O.exposure_codes(sym, fr(new), fr(equity), [(s, fr(n)) for s, n in held], groups=[g for g in groups],
                                position_pct=fr(cfg.max_position_notional_pct), total_pct=fr(cfg.max_total_exposure_pct),
                                symbol_pct=fr(cfg.max_symbol_concentration_pct),
                                correlated_pct=fr(cfg.max_correlated_exposure_pct),
                                max_positions=cfg.max_concurrent_positions)
        assert got == want
        total_unreal = sum((fr(p.unrealized_pnl) for p in pf.positions), F(0))
        assert rules.loss_limit_violations(pf, cfg) == O.loss_codes(
            fr(equity), fr(peak), fr(today), fr(week), total_unreal, daily_pct=fr(cfg.max_daily_loss_pct),
            weekly_pct=fr(cfg.max_weekly_loss_pct), drawdown_pct=fr(cfg.max_drawdown_pct))


def test_numeric_policy_agrees_with_the_oracle_on_seeded_cases():
    rng = random.Random(2026)
    q = fr(POL.quote_quantum)
    tick = F(1, 100)
    for _ in range(400):
        raw, slip = dec(rng, 100, 10**7, 2), dec(rng, 0, 50, 0)
        qty = dec(rng, 1, 10**9, 10)  # scale 10: qty x price needs more digits than the 1e-8 quantum, so rounding happens
        for side, s in ((Side.BUY, "BUY"), (Side.SELL, "SELL")):
            px = POL.fill_price(side, raw, slip, D("0.01"), True)
            assert fr(px) == O.fill_price(s, fr(raw), fr(slip), tick)
            g = POL.gross(side, qty, px)
            assert fr(g) == O.gross(s, fr(qty), fr(px), q)
        fee_rate = dec(rng, 0, 30, 4)
        assert fr(POL.fee(g, fee_rate)) == O.fee(fr(g), fr(fee_rate), q)
        held = dec(rng, 2, 10**6, 6)
        sold = D(rng.randint(1, int(held.scaleb(6)))).scaleb(-6)
        pool, cost = dec(rng, 0, 10**6, 8), dec(rng, 1, 10**9, 8)
        assert tuple(fr(x) for x in POL.split_entry_fee(pool, sold, held)) == O.split_entry_fee(fr(pool), fr(sold), fr(held), q)
        assert fr(POL.removed_cost(cost, sold, held)) == O.removed_cost(fr(cost), fr(sold), fr(held), q)


def test_the_oracle_module_imports_nothing_from_tradeplat():
    import ast
    from pathlib import Path
    tree = ast.parse((Path(__file__).parent / "exact_oracle.py").read_text())
    mods = {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)} | {
        a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    assert mods == {"fractions", "math"}
