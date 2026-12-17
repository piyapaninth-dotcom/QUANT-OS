"""Exchange risk inputs (valuation, reservations, free cash, fill-time budget) are exact (M5-G4-B-D2)."""
from contextlib import contextmanager
from dataclasses import replace
from decimal import ROUND_CEILING, ROUND_DOWN, ROUND_FLOOR, ROUND_HALF_EVEN, ROUND_UP, Inexact, Rounded, localcontext
from decimal import Decimal as D
from fractions import Fraction as F

import pytest

import tradeplat.paper.exchange as exm
from tests.test_paper_exact_fills import state, stop_scenario_bars
from tests.test_paper_numeric import NOW, POL, _bar, _setup
from tests.test_paper_regression import ENTRY_BAR
from tradeplat.paper.exact_units import ExactArithmeticError
from tradeplat.paper.exchange import Pos, _dec, _fr, _free_cash
from tradeplat.paper.numeric import NumericError

MODES = [ROUND_UP, ROUND_DOWN, ROUND_HALF_EVEN, ROUND_CEILING, ROUND_FLOOR]
CONTEXTS = [(p, m, t) for p in (1, 2, 3, 28, 80) for m in MODES for t in (False, True)]
MARKS = {"BTCUSDT": D("100123.456789123")}
Q = POL.quote_quantum


@contextmanager
def under(ctx):
    prec, mode, traps = ctx
    with localcontext() as c:
        c.prec, c.rounding = prec, mode
        if traps:
            c.traps[Inexact] = c.traps[Rounded] = True
        yield


def held(cfg):
    ex, _ = _setup(cfg)
    ex.on_bar(_bar(0, *ENTRY_BAR))
    assert ex.positions["BTCUSDT"].qty > 0
    return ex


def test_the_whole_bar_sequence_is_identical_in_every_context_including_precision_one(cfg):
    ref, _ = _setup(cfg)
    stop_scenario_bars(ref)
    for ctx in CONTEXTS:
        ex, _ = _setup(cfg)
        with under(ctx):
            stop_scenario_bars(ex)
            clean = ex.reconcile()
        assert clean == [] and state(ex) == state(ref), ctx


def test_the_snapshot_equals_an_independent_fraction_calculation_in_every_context(cfg):
    ex = held(cfg)
    p = ex.positions["BTCUSDT"]
    value = F(p.qty) * F(MARKS["BTCUSDT"])
    for ctx in CONTEXTS:
        with under(ctx):
            s = ex.portfolio_snapshot(MARKS, NOW)
        assert F(s.positions[0].notional) == value and F(s.positions[0].unrealized_pnl) == value - F(p.cost)
        assert F(s.equity) == F(ex.cash) + value and s.available_cash <= ex.cash


def _live_copy(order, n, **kw):
    return replace(order, order_id=f"x{n}", **kw)


def test_reservations_are_exact_thirds_summed_before_rounding(cfg):
    ex, order = _setup(cfg)
    ex.orders.clear()
    for n in range(3):  # three live entries each holding exactly 100/3
        ex.orders[f"x{n}"] = _live_copy(order, n, qty=D(3), filled_qty=D(2), reserved_cash=D(100))
    assert all(o.remaining == 1 for o in ex.orders.values())
    for ctx in CONTEXTS:
        with under(ctx):
            r = ex._reserved()
        assert r == F(100)  # three rounded thirds would never add up to exactly 100
    with under((3, ROUND_UP, True)):
        s = ex.portfolio_snapshot({}, NOW)
    assert s.available_cash == D(9900)


def test_free_cash_is_rounded_down_to_the_quote_quantum_and_never_overstated(cfg):
    ex, order = _setup(cfg)
    ex.orders.clear()
    ex.orders["x"] = _live_copy(order, 0, qty=D(3), filled_qty=D(1), reserved_cash=D(100))  # holds 200/3
    exact = F(10_000) - F(200, 3)
    s = ex.portfolio_snapshot({}, NOW)
    assert s.available_cash == D("9933.33333333") and F(s.available_cash) <= exact < F(s.available_cash) + F(Q)


def test_free_cash_rounding_is_lossless_for_a_requirement_on_the_quantum_grid():
    q = D("1E-8")
    for cash_num in range(0, 40):
        cash = F(cash_num, 7) * F(1, 3)  # repeating values
        for required_units in range(0, 4_000_000_000, 123_456_789):
            required = F(required_units, 10**8)
            free = _dec(max(cash, F(0)) // F(q) * F(q))
            assert (required > F(free)) == (required > cash)
    assert _free_cash(F(5), F(7), q) == 0  # never negative


def test_the_fill_time_cash_decision_matches_the_exact_comparison_at_the_boundary(cfg):
    ex, order = _setup(cfg)
    ex.positions.setdefault("BTCUSDT", Pos())
    bar = _bar(0, *ENTRY_BAR)
    qty, price = order.qty, D("100500")
    required = POL.gross(exm.Side.BUY, qty, price)
    required += POL.fee(required, ex.cfg.taker_fee_rate)
    other = ex.cash - required  # another live entry holds exactly what leaves `required` free
    for extra, expect in ((D(0), False), (Q, True), (-Q, False)):
        ex.orders.pop("other", None)
        ex.orders["other"] = replace(order, order_id="other", parent_id=None, qty=D(1), filled_qty=D(0),
                                     reserved_cash=other + extra)
        for ctx in ((1, ROUND_UP, True), (3, ROUND_DOWN, False), (28, ROUND_HALF_EVEN, True)):
            with under(ctx):
                v, _ = ex._entry_violations(order, qty, price, bar)
            assert ("insufficient_cash" in v) is expect, (extra, ctx)


def test_the_fill_time_budget_is_exact_and_the_same_in_every_context(cfg):
    ex, order = _setup(cfg)
    ex.positions.setdefault("BTCUSDT", Pos())
    bar = _bar(0, *ENTRY_BAR)
    ref = ex._entry_violations(order, order.qty, D("100500"), bar)
    for ctx in CONTEXTS:
        with under(ctx):
            got = ex._entry_violations(order, order.qty, D("100500"), bar)
        assert got == ref, ctx
    assert F(ref[1]) == F(ex.cash) * F(cfg.max_risk_per_trade_pct) / 100


def test_the_high_water_mark_advances_exactly_never_falls_and_survives_a_failed_snapshot(cfg, monkeypatch):
    ex = held(cfg)
    start = ex._peak
    up = {"BTCUSDT": D("200000.123456789")}
    assert ex.portfolio_snapshot(up, NOW).equity > start and ex._peak == start  # a snapshot is read-only
    s = ex.record_valuation(up, NOW, action_id="v1")
    assert ex._peak == s.equity > start
    high = ex._peak
    ex.record_valuation({"BTCUSDT": D("1000")}, NOW, action_id="v2")  # a lower equity never lowers it
    assert ex._peak == high
    monkeypatch.setattr(ex.ledger, "realized_net_since", lambda _t: (_ for _ in ()).throw(RuntimeError("x")))
    with pytest.raises(RuntimeError):
        ex.record_valuation({"BTCUSDT": D("900000")}, NOW, action_id="v3")  # would be a new high, but it failed
    assert ex._peak == high


def test_the_fill_time_check_does_not_touch_the_high_water_mark(cfg):
    ex, order = _setup(cfg)
    ex.positions.setdefault("BTCUSDT", Pos())
    before = ex._peak
    ex._entry_violations(order, order.qty, D("100500"), _bar(0, *ENTRY_BAR))
    assert ex._peak == before


def test_a_missing_mark_for_a_held_symbol_is_still_refused(cfg):
    ex = held(cfg)
    with pytest.raises(ValueError, match="no mark price"):
        ex.portfolio_snapshot({}, NOW)


def test_conversion_helpers_are_exact_refuse_bad_input_and_never_round():
    with under((1, ROUND_UP, True)):
        assert _dec(F(1, 8)) == D("0.125") and _dec(F(-7, 2)) == D("-3.5") and _dec(F(0)) == 0
        assert _fr(D("1.23456789012345678901234567890123456789")) == F(D("1.23456789012345678901234567890123456789"))
    for bad in (1.5, 7, "1", None, D("NaN"), D("Infinity")):
        with pytest.raises(ExactArithmeticError, match="^invalid amount$"):
            _fr(bad)
    with pytest.raises(NumericError, match="^value has no finite decimal form$"):
        _dec(F(1, 3))
    with pytest.raises(NumericError):
        _dec(F(1, 2**41))


def test_the_fill_time_valuation_of_a_held_position_is_exact_in_every_context(cfg):
    ex, order = _setup(cfg)
    ex.on_bar(_bar(0, *ENTRY_BAR))  # now held: a further entry fill values the existing position
    held_qty, cost = ex.positions["BTCUSDT"].qty, ex.positions["BTCUSDT"].cost
    price, bar = D("100123.456789123"), _bar(1, *ENTRY_BAR)
    ref = ex._entry_violations(order, D("0.001"), price, bar)
    value = F(held_qty) * F(price)
    assert F(ref[1]) == (F(ex.cash) + value) * F(cfg.max_risk_per_trade_pct) / 100  # budget from the exact equity
    for ctx in CONTEXTS:
        with under(ctx):
            assert ex._entry_violations(order, D("0.001"), price, bar) == ref, ctx
    assert cost > 0
