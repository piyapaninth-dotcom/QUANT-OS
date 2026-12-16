"""Fill posting and fill-derived reconciliation are exact whatever the ambient Decimal context (M5-G4-B-C1)."""
from decimal import ROUND_CEILING, ROUND_DOWN, ROUND_HALF_EVEN, ROUND_UP, Inexact, Rounded, localcontext
from decimal import Decimal as D
from fractions import Fraction

import pytest

from tests.test_paper_numeric import _bar, _fee_scenario, _setup
from tests.test_paper_regression import ENTRY_BAR, STOP_GAP
from tradeplat.paper.exact_units import ExactArithmeticError, add, from_units, sub, to_units, total
from tradeplat.paper.exchange import Pos
from tradeplat.paper.fills import Side
from tradeplat.paper.ledger import CASH, FEES, REALIZED, asset

CONTEXTS = [(3, ROUND_UP), (28, ROUND_HALF_EVEN), (80, ROUND_DOWN), (5, ROUND_CEILING)]


def state(ex):
    return ([(e.entry_id, e.lines, e.meta) for e in ex.ledger.entries], list(ex.fills),
            {k: (p.qty, p.cost, p.entry_fees, p.lifecycle_id) for k, p in ex.positions.items()},
            ex.cash, [(o.order_id, o.status, o.filled_qty) for o in ex.orders.values()])


def stop_scenario_bars(ex):
    ex.on_bar(_bar(0, *ENTRY_BAR))
    ex.on_bar(_bar(1, *STOP_GAP))


@pytest.mark.parametrize(("prec", "rounding"), CONTEXTS)
def test_entry_and_stop_exit_are_identical_under_any_ambient_context(cfg, prec, rounding):
    ref, _ = _setup(cfg)
    stop_scenario_bars(ref)
    ex, _ = _setup(cfg)
    with localcontext() as ctx:
        ctx.prec, ctx.rounding = prec, rounding
        stop_scenario_bars(ex)
        assert ex.reconcile() == []
    assert state(ex) == state(ref) and ex.positions["BTCUSDT"].qty == 0 and ex.fills[-1].side is Side.SELL


@pytest.mark.parametrize(("prec", "rounding"), CONTEXTS)
def test_partial_entries_and_exits_reconcile_identically_under_any_ambient_context(cfg, prec, rounding):
    ref = _fee_scenario(cfg)[0]
    ex, _, order = _fee_scenario(cfg)
    # replay the same fills' reconciliation under the odd context: the fill replay and journal checks are exact
    with localcontext() as ctx:
        ctx.prec, ctx.rounding = prec, rounding
        assert ex.reconcile() == []
    assert state(ex) == state(ref) and order.order_id in ex.orders


def test_posted_cash_legs_equal_an_independent_fraction_calculation(cfg):
    ex, _ = _setup(cfg)
    with localcontext() as ctx:
        ctx.prec = 3
        stop_scenario_bars(ex)
    for f in ex.fills:
        lines = {x.account: x for x in next(e for e in ex.ledger.entries if e.entry_id == f.fill_id).lines}
        fee, moved = Fraction(f.fee), Fraction(lines[CASH].debit) - Fraction(lines[CASH].credit)
        assert Fraction(lines[FEES].debit) == fee
        if f.side is Side.BUY:
            assert moved == -(Fraction(lines[asset(f.symbol)].debit) + fee)
        else:  # gross = cost removed plus realized P&L; cash receives gross minus the fee
            real = lines.get(REALIZED)
            pnl = Fraction(real.credit) - Fraction(real.debit) if real else Fraction(0)
            assert moved == Fraction(lines[asset(f.symbol)].credit) + pnl - fee
    assert ex.reconcile() == []


# precision 1 is excluded on purpose: the execution-time RISK check (valuation arithmetic, G4-B-D) still reads the
# ambient context and refuses the entry there (stop_risk_exceeds_budget); fills.py itself is exact at any precision.
@pytest.mark.parametrize(("prec", "rounding"), [(2, ROUND_DOWN), *CONTEXTS])
def test_even_a_two_digit_context_gives_the_same_bars(cfg, prec, rounding):
    ref, _ = _setup(cfg)
    stop_scenario_bars(ref)
    ex, _ = _setup(cfg)
    with localcontext() as ctx:
        ctx.prec, ctx.rounding = prec, rounding
        stop_scenario_bars(ex)
        assert ex.reconcile() == []
    assert state(ex) == state(ref) and ex.fills[-1].side is Side.SELL


def test_exact_helpers_add_and_subtract_without_rounding_or_context():
    big = D("99999999999999999999.999999999999999999")
    with localcontext() as ctx:
        ctx.prec = 2
        assert add(big, D("0.000000000000000001")) == D("100000000000000000000")
        assert sub(D("0.3"), D("0.1")) == D("0.2") and total([D("0.1")] * 10) == D(1)
        assert add() == 0 and from_units(to_units(D("1.5"))) == D("1.5")
    for bad in (D("NaN"), 1, 1.5, "1", None, D("1E+21"), D("0.0000000000000000001")):
        with pytest.raises(ExactArithmeticError) as err:
            add(D(1), bad)  # type: ignore[arg-type]
        assert str(err.value) == "invalid amount"


def test_exact_helpers_do_not_even_need_rounding_with_the_traps_on():
    with localcontext() as ctx:
        ctx.prec = 3
        ctx.traps[Inexact] = ctx.traps[Rounded] = True
        assert add(D("1234567.123456789"), D("0.000000001")) == D("1234567.12345679")
        assert sub(D("0"), D("5")) == D("-5") and total([D("0.1"), D("0.2"), D("0.3")]) == D("0.6")


def test_an_over_wide_fill_value_is_a_fixed_finding_not_a_crash(cfg):
    from dataclasses import replace

    ex, _ = _setup(cfg)
    stop_scenario_bars(ex)
    ex.fills[0] = replace(ex.fills[0], qty=D("1" * 25))  # more integer digits than NUMERIC(38,18) holds
    p = ex.reconcile()
    assert "fills: replay_failed" in p and all(x.count(" ") <= 2 for x in p)


def _partial_scenario(cfg, context=None, *, close=True):
    """The _fee_scenario order flow (two partial entries, manual close, two partial exits); the bars are processed under
    the given ambient context. Submission is always at the default context (risk-facing arithmetic is G4-B-D)."""
    from datetime import timedelta

    from tests.conftest import NOW, proposal_dict
    from tests.test_paper_numeric import POL, _market
    from tradeplat.core.schemas import TradeProposal
    from tradeplat.paper.exchange import PaperExchange
    from tradeplat.paper.fills import OrderType

    h = timedelta(hours=1)
    ex = PaperExchange(cfg, D(10_000), NOW, POL)
    ex.submit_entry(TradeProposal(**proposal_dict(proposed_position_size="0.010", proposed_take_profit="130000")),
                    _market("0.001", "0.1"), kind=OrderType.MARKET, now=NOW, marks={})
    with localcontext() as ctx:
        if context is not None:
            ctx.prec, ctx.rounding = context
        ex.on_bar(_bar(0, "100000", "100500", "99500", "100200", v="0.04"))
        ex.on_bar(_bar(1, "100200", "100500", "99500", "100200", v="0.04"))
        if close:
            ex.close_position("BTCUSDT", NOW + 2 * h, D("0.001"))
            ex.on_bar(_bar(2, "100300", "100500", "99500", "100200", v="0.03"))
            ex.on_bar(_bar(3, "100300", "100500", "99500", "100200", v="5"))
        assert ex.reconcile() == []
    return ex


@pytest.mark.parametrize("close", [True, False])
@pytest.mark.parametrize(("prec", "rounding"), CONTEXTS)
def test_partial_fills_accumulate_exactly_under_any_ambient_context(cfg, prec, rounding, close):
    ref = _partial_scenario(cfg, close=close)
    ex = _partial_scenario(cfg, (prec, rounding), close=close)  # reconcile() inside checks every sum independently
    assert len(ex.fills) == (4 if close else 2)
    assert state(ex) == state(ref)  # prices, quantities, lines, meta, positions, orders and cash: the whole bar


def test_a_fill_value_the_exact_arithmetic_refuses_is_a_fixed_finding_not_a_crash(cfg):
    from dataclasses import replace

    ex = _partial_scenario(cfg, close=False)
    ex.fills[0] = replace(ex.fills[0], fee=D("1.0000000000000000001"))  # 19 fractional digits: not representable
    p = ex.reconcile()
    assert "fills: replay_failed" in p and p == sorted(set(p), key=p.index)  # fixed text, no duplicates


def _apply_twice_under(cfg, context):
    from dataclasses import replace as _replace

    ex, order = _setup(cfg)
    bar = _bar(0, *ENTRY_BAR)
    order = _replace(order, qty=D("1"), filled_qty=D(0), step_size=D("0.00000001"), tick_size=D("0.00000001"))
    ex.orders[order.order_id] = order
    ex.positions.setdefault("BTCUSDT", Pos())
    with localcontext() as ctx:
        ctx.prec, ctx.rounding = context
        ex._apply(order, D("0.00123457"), D("100000"), bar)
        ex._apply(order, D("0.00123457"), D("100000"), _bar(1, *ENTRY_BAR))
    return ex, order


@pytest.mark.parametrize(("prec", "rounding"), CONTEXTS)
def test_quantities_and_filled_quantity_are_summed_exactly(cfg, prec, rounding):
    ex, order = _apply_twice_under(cfg, (prec, rounding))
    assert ex.positions["BTCUSDT"].qty == D("0.00246914") and order.filled_qty == D("0.00246914")
    with localcontext() as ctx:
        ctx.prec, ctx.rounding = prec, rounding
        assert order.remaining == D("0.99753086")


def test_a_participation_cap_that_rounds_up_in_decimal_must_not_buy_an_extra_step(cfg):
    """Cap = 0.1 x volume = 0.0049999, below five steps of 0.001; a rounding context would read 0.00500."""
    from tests.conftest import NOW, proposal_dict
    from tests.test_paper_numeric import POL, _market
    from tradeplat.core.schemas import TradeProposal
    from tradeplat.paper.exchange import PaperExchange
    from tradeplat.paper.fills import OrderType

    def run(context):
        ex = PaperExchange(cfg, D(10_000), NOW, POL)
        ex.submit_entry(TradeProposal(**proposal_dict(proposed_position_size="0.010", proposed_take_profit="130000")),
                        _market("0.001", "0.1"), kind=OrderType.MARKET, now=NOW, marks={})
        with localcontext() as ctx:
            if context:
                ctx.prec, ctx.rounding = context
            ex.on_bar(_bar(0, "100000", "100500", "99500", "100200", v="0.049999"))
        return ex

    for context in (None, (3, ROUND_UP), (2, ROUND_CEILING)):
        ex = run(context)
        assert [f.qty for f in ex.fills] == [D("0.004")], context


def test_an_exit_never_sells_more_than_its_own_remaining_quantity(cfg):
    from dataclasses import replace

    from tradeplat.paper.fills import OrderType as OT

    ex, entry = _setup(cfg)
    ex.on_bar(_bar(0, *ENTRY_BAR))
    held = ex.positions["BTCUSDT"].qty
    stop = next(o for o in ex.orders.values() if o.parent_id == entry.order_id and o.kind is OT.STOP_LOSS)
    half = held / 2
    ex.orders[stop.order_id] = replace(stop, qty=half)  # an exit that covers only part of the position
    ex.on_bar(_bar(1, *STOP_GAP))
    sold = [f for f in ex.fills if f.side is Side.SELL]
    assert [f.qty for f in sold] == [half] and ex.positions["BTCUSDT"].qty == held - half
