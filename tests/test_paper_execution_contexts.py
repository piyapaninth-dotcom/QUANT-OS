"""Complete paper execution (bars -> fills -> ledger -> positions -> events -> reconcile) is identical in every Decimal
context and agrees with the independent oracle, checked against the POSTED ledger lines and fill metadata
(M5-G4-B-D4-B3). Exchanges are built (and entries submitted) outside the tested context; only the bars run inside."""
# ruff: noqa: E501, SLF001
from collections import defaultdict
from datetime import timedelta
from decimal import ROUND_CEILING, ROUND_DOWN, ROUND_FLOOR, ROUND_HALF_EVEN, ROUND_UP, Inexact, Rounded, localcontext
from decimal import Decimal as D
from fractions import Fraction as F
from math import floor

import pytest

from tests import exact_oracle as O
from tests.conftest import NOW, proposal_dict
from tests.test_paper_numeric import POL, _bar
from tests.test_paper_regression import ENTRY_BAR, STOP_GAP
from tradeplat.core.schemas import MarketSnapshot, SymbolRules, TradeProposal
from tradeplat.paper.bars import BarConflictError, BarOrderError
from tradeplat.paper.exchange import PaperExchange, ReportingFailure, Status
from tradeplat.paper.fills import Bar, OrderType, Side
from tradeplat.paper.ledger import CASH, FEES, REALIZED, asset
from tradeplat.paper.numeric import NumericError, NumericPolicy

H = timedelta(hours=1)
MODES = [ROUND_UP, ROUND_DOWN, ROUND_HALF_EVEN, ROUND_CEILING, ROUND_FLOOR]
CONTEXTS = [(p, m, t) for p in (1, 2, 3, 28, 80) for m in MODES for t in (False, True)]
LOOSE = dict(max_risk_per_trade_pct=D(100), max_position_notional_pct=D(100), max_total_exposure_pct=D(100),
             max_symbol_concentration_pct=D(100), max_correlated_exposure_pct=D(100))
Q = F(1, 10**8)


def fr(x) -> F:
    return F(str(x))


def prop(**over) -> TradeProposal:
    return TradeProposal(**proposal_dict(**over))


def market(step="0.001", tick="0.1") -> MarketSnapshot:
    return MarketSnapshot(symbol="BTCUSDT", bid=D("99999.9"), ask=D("100000.0"), quote_volume_24h=D("1e10"),
                          rules=SymbolRules(tick_size=D(tick), step_size=D(step), min_qty=D(step), max_qty=D(1000),
                                            min_notional=D(10)))


def build(cfg, *, cash="10000", update=None, kind=OrderType.MARKET, policy=POL, step="0.001", tick="0.1", **over):
    ex = PaperExchange(cfg.model_copy(update=update) if update else cfg, D(cash), NOW, policy)
    d, o = ex.submit_entry(prop(**over), market(step, tick), kind=kind, now=NOW, marks={})
    assert d.approved, d.violations
    return ex, o


def bars_of(*specs):
    return [_bar(i, *s[:4], v=(s[4] if len(s) > 4 else "100")) for i, s in specs]


# ---- scenarios: build(cfg) -> (exchange, play); play(ex) runs inside the tested context and returns the bars it fed ----
def sc_limit_trade_through_then_stop_gap(cfg):
    ex, _ = build(cfg, kind=OrderType.LIMIT)
    return ex, lambda e: [e.on_bar(b) and None or b for b in (_bar(0, *ENTRY_BAR), _bar(1, *STOP_GAP))]


def sc_market_entry_then_take_profit(cfg):
    ex, _ = build(cfg)
    bs = [_bar(0, "100000", "100500", "99500", "100200"), _bar(1, "101000", "104000", "100500", "103500")]
    return ex, lambda e: [e.on_bar(b) and None or b for b in bs]


def sc_partial_entry_manual_close(cfg):
    ex, _ = build(cfg, proposed_take_profit="130000")
    bs = [_bar(0, "100000", "100500", "99500", "100200", v="0.04"), _bar(1, "100200", "100500", "99500", "100200", v="0.04"),
          _bar(2, "100300", "100500", "99500", "100200", v="0.03"), _bar(3, "100300", "100500", "99500", "100200", v="5")]

    def play(e):
        out = []
        for i, b in enumerate(bs):
            if i == 2:
                e.close_position("BTCUSDT", NOW + 2 * H, action_id=str(NOW + 2 * H), actor="t")
            e.on_bar(b)
            out.append(b)
        return out
    return ex, play


def sc_eight_decimal_partial_lifecycle(cfg):
    """Prices and quantity on the 1e-8 grid so that every rounding rule (gross, fee, removed cost, fee pool) really bites."""
    ex, _ = build(cfg, step="0.00000001", tick="0.00000001", proposed_entry="100000.12345678", proposed_stop_loss="99000.12345678",
                  proposed_take_profit="103000.12345678", proposed_position_size="0.00123457")
    bs = [_bar(0, "100000.12345678", "100500", "99500", "100200"), _bar(1, "101000.5", "104000", "100500", "103500", v="0.005"),
          _bar(2, "101000.5", "104000", "100500", "103500", v="0.005"), _bar(3, "101000.5", "104000", "100500", "103500")]
    return ex, lambda e: [e.on_bar(b) and None or b for b in bs]


def sc_partial_take_profit_then_final_stop(cfg):
    ex, _ = build(cfg)
    bs = [_bar(0, "100000", "100500", "99500", "100200"), _bar(1, "101000", "104000", "100500", "103500", v="0.04"),
          _bar(2, "98000", "98500", "97000", "97500")]
    return ex, lambda e: [e.on_bar(b) and None or b for b in bs]


def sc_entry_refused_at_fill(cfg):
    ex, _ = build(cfg)
    bs = [_bar(0, "100000", "100500", "99500", "100200", v="0.04"), _bar(1, "300000", "301000", "299000", "300500", v="0.04")]
    return ex, lambda e: [e.on_bar(b) and None or b for b in bs]


def sc_two_lifecycles_on_one_symbol(cfg):
    ex, _ = build(cfg, kind=OrderType.LIMIT)
    t2 = NOW + 2 * H  # fresh data for the second proposal
    p2 = prop(trade_id="t-00000002", proposed_entry="89000", proposed_stop_loss="88000", proposed_take_profit="91000",
              data_timestamps={"price": t2 - timedelta(seconds=5), "orderbook": t2 - timedelta(seconds=10)})

    def play(e):
        out = []
        for b in (_bar(0, *ENTRY_BAR), _bar(1, *STOP_GAP)):
            e.on_bar(b)
            out.append(b)
        d2, _ = e.submit_entry(p2, market(), kind=OrderType.MARKET, now=t2, marks={"BTCUSDT": D("89000")})
        assert d2.approved, d2.violations
        for b in (_bar(2, "90000", "90500", "89500", "90200"), _bar(3, "90300", "92000", "89500", "91500")):
            e.on_bar(b)
            out.append(b)
        return out
    return ex, play


def sc_protective_exits_run_while_halted(cfg):
    ex, _ = build(cfg)

    def play(e):
        e.on_bar(b0 := _bar(0, "100000", "100500", "99500", "100200"))
        e.halt(now=NOW + H)
        e.on_bar(b1 := _bar(1, *STOP_GAP))
        return [b0, b1]
    return ex, play


def sc_integrity_blocked_entry_never_fills(cfg):
    ex, _ = build(cfg)
    ex.reporting_failures.append(ReportingFailure("accounting_integrity", "x", "k", "fixed"))
    return ex, lambda e: [e.on_bar(b) and None or b for b in (_bar(0, *ENTRY_BAR),)]


def _risk_pct_for_stop_boundary(offset: F) -> D:
    px = O.fill_price("BUY", F(104000), F(5), F(1, 10))  # the market entry fills at the bar open plus slippage
    gross = O.gross("BUY", F("0.01"), px, Q)
    loss = gross + O.fee(gross, F("0.001"), Q) - F("0.01") * F(99000) * (1 - F("0.001")) + offset
    return D(loss.numerator) / D(loss.denominator) / 100  # budget = equity (10000) * pct / 100 = loss + offset


def sc_stop_risk_exactly_at_budget(cfg):
    pct = _risk_pct_for_stop_boundary(F(0))
    assert F(str(pct)) * 100 == F(str(pct * 100)) and pct * 100 == D("52.55052") / 1  # an exact decimal budget of 52.55052
    ex, _ = build(cfg, update=dict(max_risk_per_trade_pct=pct))
    return ex, lambda e: [e.on_bar(b) and None or b for b in (_bar(0, "104000", "104500", "103500", "104200"),)]


def sc_stop_risk_one_quantum_over_budget(cfg):
    pct = _risk_pct_for_stop_boundary(-Q)  # budget one quote quantum BELOW the loss
    ex, _ = build(cfg, update=dict(max_risk_per_trade_pct=pct))
    return ex, lambda e: [e.on_bar(b) and None or b for b in (_bar(0, "104000", "104500", "103500", "104200"),)]


def sc_cash_exactly_sufficient_at_fill(cfg):
    ex, _ = build(cfg, cash="1001.5005", update=LOOSE)  # entry fills at 100050.0: gross 1000.5 + fee 1.0005
    return ex, lambda e: [e.on_bar(b) and None or b for b in (_bar(0, "100000", "100500", "99500", "100200"),)]


def sc_cash_one_quantum_short_at_fill(cfg):
    ex, _ = build(cfg, cash="1001.50049999", update=LOOSE)
    return ex, lambda e: [e.on_bar(b) and None or b for b in (_bar(0, "100000", "100500", "99500", "100200"),)]


def sc_position_exposure_exactly_at_limit(cfg):
    ex, _ = build(cfg, update=dict(max_position_notional_pct=D("10.005")))  # 1000.5 of 10000 at the fill
    return ex, lambda e: [e.on_bar(b) and None or b for b in (_bar(0, "100000", "100500", "99500", "100200"),)]


def sc_position_exposure_one_hair_over(cfg):
    ex, _ = build(cfg, update=dict(max_position_notional_pct=D("10.00499999")))
    return ex, lambda e: [e.on_bar(b) and None or b for b in (_bar(0, "100000", "100500", "99500", "100200"),)]


SCENARIOS = [sc_limit_trade_through_then_stop_gap, sc_market_entry_then_take_profit, sc_partial_entry_manual_close,
             sc_eight_decimal_partial_lifecycle,
             sc_partial_take_profit_then_final_stop, sc_entry_refused_at_fill, sc_two_lifecycles_on_one_symbol,
             sc_protective_exits_run_while_halted, sc_integrity_blocked_entry_never_fills, sc_stop_risk_exactly_at_budget,
             sc_stop_risk_one_quantum_over_budget, sc_cash_exactly_sufficient_at_fill, sc_cash_one_quantum_short_at_fill,
             sc_position_exposure_exactly_at_limit, sc_position_exposure_one_hair_over]


def full_state(ex: PaperExchange) -> str:
    """Everything an execution may touch, as text (repr keeps Decimal exponents)."""
    return repr(([(e.entry_id, e.at, e.memo, e.lines, e.meta) for e in ex.ledger.entries], list(ex.fills),
                 [(k, repr(o)) for k, o in ex.orders.items()], {k: repr(p) for k, p in ex.positions.items()}, ex.cash,
                 {a: ex.ledger.balance(a) for a in (CASH, FEES, REALIZED, "CAPITAL", asset("BTCUSDT"))},
                 sorted((k, repr(v)) for k, v in ex._lifecycles.items()), sorted(ex._fill_budgets.items()),
                 [repr(e) for e in ex.risk_events], sorted(ex._event_ids.items()), list(ex.reporting_failures),
                 ex.halted, ex.integrity_blocked, sorted(ex._bars.items()), sorted(ex._checkpoint.items()),
                 [repr(g) for g in ex._bar_gaps], sorted(ex._marks.items()), ex._peak, ex.reconcile()))


def run(scenario, cfg, ctx=None):
    ex, play = scenario(cfg)  # built outside any tested context
    if ctx is None:
        bars = play(ex)
        return ex, bars, full_state(ex)
    prec, mode, traps = ctx
    with localcontext() as c:
        c.prec, c.rounding = prec, mode
        if traps:
            c.traps[Inexact] = c.traps[Rounded] = True
        c.flags[Inexact] = c.flags[Rounded] = True  # a pre-existing nonempty flag state: it must come out unchanged
        before = (c.prec, c.rounding, dict(c.traps), dict(c.flags))
        bars = play(ex)
        ex.reconcile()  # also run inside the tested context; its result is part of the compared state
        assert (c.prec, c.rounding, dict(c.traps), dict(c.flags)) == before, "the caller's context changed"
    return ex, bars, full_state(ex)


@pytest.mark.parametrize("scenario", SCENARIOS, ids=lambda s: s.__name__)
def test_the_whole_execution_is_identical_in_every_context(cfg, scenario):
    ref = run(scenario, cfg)[2]
    for ctx in CONTEXTS:
        assert run(scenario, cfg, ctx)[2] == ref, ctx


# ---- the independent oracle, against the POSTED ledger lines and fill metadata ---------------------------------------
def raw_level(order, bar: Bar) -> F:
    """The price an order would trade at before slippage and the tick (the documented bar rules), by hand."""
    o, level = fr(bar.open), None if order.price is None else fr(order.price)
    if order.kind is OrderType.MARKET:
        return o
    if order.kind is OrderType.LIMIT:  # a buy limit
        return o if o < level else level
    if order.kind is OrderType.TAKE_PROFIT:
        return o if o > level else level
    return o if o <= level else level  # stop loss: a gap through the stop trades at the open


def audit(ex: PaperExchange, bars: list[Bar], cfg):
    """Replay every fill with the oracle only, then compare with what was posted."""
    by_key = {b.key: b for b in bars}
    remaining = {o.order_id: fr(o.qty) for o in ex.orders.values()}
    pos_qty = pos_cost = pool = F(0)
    cash = fr(ex.initial_cash)
    realized = fees = F(0)
    slip, rate, part = fr(cfg.slippage_bps), fr(cfg.taker_fee_rate), F(1, 10)
    flows: dict[str, tuple[list, list]] = defaultdict(lambda: ([], []))
    for f in ex.fills:
        order = ex.orders[f.order_id]
        bar = by_key[f.fill_id[len(f.order_id) + 1:]]
        side = "BUY" if f.side is Side.BUY else "SELL"
        slips = order.kind in (OrderType.MARKET, OrderType.STOP_LOSS)
        price = O.fill_price(side, raw_level(order, bar), slip, fr(order.tick_size), slips)
        wanted = remaining[order.order_id] if side == "BUY" else pos_qty
        qty = floor(min(remaining[order.order_id], fr(bar.volume) * part, wanted) / fr(order.step_size)) * fr(order.step_size)
        assert (fr(f.price), fr(f.qty)) == (price, qty), f.fill_id
        gross = O.gross(side, qty, price, Q)
        fee = O.fee(gross, rate, Q)
        assert fr(f.fee) == fee
        posted = ex.ledger._by_id[f.fill_id]
        net = defaultdict(F)
        for x in posted.lines:
            net[x.account] += fr(x.debit) - fr(x.credit)
        if side == "BUY":
            pos_qty, pos_cost, pool = pos_qty + qty, pos_cost + gross, pool + fee
            assert dict(net) == {asset("BTCUSDT"): gross, FEES: fee, CASH: -(gross + fee)}
            cash -= gross + fee
            fees += fee
            flows[order.order_id][0].append((gross, fee))
        else:
            removed = O.removed_cost(pos_cost, qty, pos_qty, Q)
            exited, pool_left = O.split_entry_fee(pool, qty, pos_qty, Q)
            pnl = O.gross_realized_pnl(gross, removed)
            want = {CASH: gross - fee, FEES: fee, asset("BTCUSDT"): -removed, REALIZED: -pnl}
            assert dict(net) == {k: v for k, v in want.items() if v}
            meta = dict(posted.meta)  # the journal evidence the exchange wrote for this sell
            assert (fr(meta["removed_cost"]), fr(meta["allocated_entry_fee"])) == (removed, exited)
            pos_qty, pos_cost, pool = pos_qty - qty, pos_cost - removed, pool_left
            cash += gross - fee
            fees += fee
            realized += pnl
            flows[order.parent_id or order.order_id][1].append((gross, fee))
        remaining[order.order_id] -= qty
    p = ex.positions["BTCUSDT"]
    assert (fr(p.qty), fr(p.cost), fr(p.entry_fees)) == (pos_qty, pos_cost, pool)
    assert fr(ex.cash) == cash and fr(ex.ledger.balance(FEES)) == fees and fr(ex.ledger.balance(REALIZED)) == -realized
    if pos_qty == 0:
        assert (p.cost, p.entry_fees) == (0, 0)  # a flat position carries no cost and no fee pool
    return flows


AUDITED = [sc_limit_trade_through_then_stop_gap, sc_market_entry_then_take_profit, sc_partial_entry_manual_close,
           sc_eight_decimal_partial_lifecycle,
           sc_partial_take_profit_then_final_stop, sc_two_lifecycles_on_one_symbol, sc_protective_exits_run_while_halted,
           sc_stop_risk_exactly_at_budget, sc_cash_exactly_sufficient_at_fill, sc_position_exposure_exactly_at_limit]


@pytest.mark.parametrize("scenario", AUDITED, ids=lambda s: s.__name__)
def test_every_fill_and_posting_agrees_with_the_oracle(cfg, scenario):
    ex, bars, _ = run(scenario, cfg)
    assert ex.fills, "the scenario must really trade"
    audit(ex, bars, cfg)
    assert ex.reconcile() == []


def test_the_stop_gap_net_loss_is_the_oracle_figure_and_exceeds_the_submission_budget(cfg):
    ex, bars, _ = run(sc_limit_trade_through_then_stop_gap, cfg)
    flows = audit(ex, bars, cfg)
    (entries, exits), = flows.values()
    net = O.lifecycle_net_loss(entries, exits)
    [event] = [e for e in ex.risk_events if e.kind.name == "STOP_GAP_LOSS"]
    ev = dict(event.evidence)
    assert fr(ev["net_loss"]) == net and net > fr(ev["submission_budget"]) == 50
    gross_pnl = sum((O.gross_realized_pnl(g, F(0)) for g, _ in exits), F(0)) - sum((g for g, _ in entries), F(0))
    assert gross_pnl != -net  # the gross realized P&L and the net lifecycle loss are different figures (fees)
    assert fr(ex.ledger.balance(REALIZED)) == -gross_pnl  # the REALIZED account holds the gross figure only


def test_the_two_lifecycles_keep_separate_budgets_and_pools(cfg):
    ex, bars, _ = run(sc_two_lifecycles_on_one_symbol, cfg)
    assert set(ex._lifecycles) == {"t-00000001:entry", "t-00000002:entry"} and ex.positions["BTCUSDT"].qty == 0
    assert len({f.fill_id for f in ex.fills}) == len(ex.fills) and len(ex.fills) == 4
    audit(ex, bars, cfg)


# ---- documented outcomes of each scenario ---------------------------------------------------------------------------
def kinds(ex):
    return [(e.kind.name, e.violations) for e in ex.risk_events]


def test_execution_time_refusals_and_boundaries_have_the_documented_outcome(cfg):
    ex, bars, _ = run(sc_entry_refused_at_fill, cfg)
    # bar 0 buys 0.004; bar 1 gaps to 300000: the take-profit sells at the open, and the entry remainder is refused
    assert [f.side for f in ex.fills] == [Side.BUY, Side.SELL] and ex.orders["t-00000001:entry"].status is Status.CANCELED
    [(kind, v)] = kinds(ex)
    assert kind == "ENTRY_REFUSED_AT_FILL" and v == ("position_notional_too_large", "stop_risk_exceeds_budget")
    first = ex.fills[0]  # equity the refusal saw: cash after the first buy plus 0.004 valued at the refused fill's price
    gross = O.gross("BUY", fr(first.qty), fr(first.price), Q)
    equity = fr(ex.initial_cash) - gross - O.fee(gross, fr(cfg.taker_fee_rate), Q) + fr(first.qty) * F(300000)
    assert O.exposure_codes("BTCUSDT", F("0.008") * F(300000), equity, [], groups=[], position_pct=fr(cfg.max_position_notional_pct), total_pct=F(10**6), symbol_pct=F(10**6), correlated_pct=F(10**6), max_positions=9) == ["position_notional_too_large"]
    for ok, bad in ((sc_stop_risk_exactly_at_budget, sc_stop_risk_one_quantum_over_budget),
                    (sc_cash_exactly_sufficient_at_fill, sc_cash_one_quantum_short_at_fill),
                    (sc_position_exposure_exactly_at_limit, sc_position_exposure_one_hair_over)):
        e_ok, e_bad = run(ok, cfg)[0], run(bad, cfg)[0]
        assert len(e_ok.fills) == 1 and not e_ok.risk_events and e_ok.reconcile() == [], ok.__name__
        assert not e_bad.fills and e_bad.reconcile() == [], bad.__name__
        [(kind, v)] = kinds(e_bad)
        assert kind == "ENTRY_REFUSED_AT_FILL" and e_bad.orders["t-00000001:entry"].status is Status.CANCELED
        assert v == {"sc_stop_risk_one_quantum_over_budget": ("stop_risk_exceeds_budget",),
                     "sc_cash_one_quantum_short_at_fill": ("insufficient_cash",),
                     "sc_position_exposure_one_hair_over": ("position_notional_too_large",)}[bad.__name__]


def test_protective_exits_run_while_halted_and_blocked_entries_never_fill(cfg):
    ex, _, _ = run(sc_protective_exits_run_while_halted, cfg)
    assert ex.halted and ex.positions["BTCUSDT"].qty == 0 and [f.side for f in ex.fills] == [Side.BUY, Side.SELL]
    ex, _, _ = run(sc_integrity_blocked_entry_never_fills, cfg)
    assert not ex.fills and ex.integrity_blocked and ex.orders["t-00000001:entry"].status is Status.CANCELED


# ---- failure and replay (default context) ------------------------------------------------------------------------------
def test_a_repeated_committed_bar_creates_nothing_and_a_conflicting_or_older_bar_is_refused_without_mutation(cfg):
    ex, bars, state = run(sc_limit_trade_through_then_stop_gap, cfg)
    assert ex.on_bar(bars[0]) == [] and full_state(ex) == state
    with pytest.raises(BarConflictError):
        ex.on_bar(_bar(0, "100500", "101000", "99900", "100801"))
    assert full_state(ex) == state
    ex2, _ = build(cfg, kind=OrderType.LIMIT)
    ex2.on_bar(_bar(5, *ENTRY_BAR))
    before = full_state(ex2)
    with pytest.raises(BarOrderError):
        ex2.on_bar(_bar(3, *ENTRY_BAR))  # older and never seen
    assert full_state(ex2) == before


def test_a_numeric_error_rolls_the_bar_back_halts_and_a_retry_adds_no_second_evidence(cfg):
    tiny = NumericPolicy(D("1e-8"), D("1e9"), D("100"), D("1e12"))  # largest fill value 100: the entry fill is too big
    ex, _ = build(cfg, policy=tiny)
    clean = full_state(ex)
    with pytest.raises(NumericError):
        ex.on_bar(_bar(0, *ENTRY_BAR))
    assert ex.halted and not ex.fills and not ex.ledger.entries[1:] and not ex._bars and not ex._checkpoint
    assert [k for k, _ in kinds(ex)] == ["HALT_ENTRY_CANCELLED", "NUMERIC_HALT"] or [k for k, _ in kinds(ex)] == ["NUMERIC_HALT"]
    once = full_state(ex)
    assert once != clean and ex.reconcile() == []
    ex.on_bar(_bar(0, *ENTRY_BAR))  # the retry: halted, so nothing buys, and no event is recorded twice
    assert len([e for e in ex.risk_events if e.kind.name == "NUMERIC_HALT"]) == 1 and not ex.fills


def test_a_rejected_entry_leaves_no_fill_and_no_ledger_entry_beyond_the_deposit(cfg):
    ex, _, _ = run(sc_cash_one_quantum_short_at_fill, cfg)
    assert [e.entry_id for e in ex.ledger.entries] == ["deposit:initial"] and not ex.fills and ex.cash == D("1001.50049999")


def test_the_exposure_boundary_fixture_is_notional_1000_5_of_equity_10000_against_a_varied_limit(cfg):
    """Fixed notional and equity; only the LIMIT varies: 10.005% is allowed (not strictly over), 10.00499999% is refused."""
    ex, bars, _ = run(sc_position_exposure_exactly_at_limit, cfg)
    f = ex.fills[0]
    notional = O.gross("BUY", fr(f.qty), fr(f.price), Q)
    assert (fr(f.qty), fr(f.price), notional) == (F("0.01"), F(100050), F("1000.5")) and fr(ex.initial_cash) == 10000
    kw = dict(total_pct=F(10**6), symbol_pct=F(10**6), correlated_pct=F(10**6), max_positions=9, groups=[])
    assert notional / 10000 * 100 == F("10.005")
    assert O.exposure_codes("BTCUSDT", notional, F(10000), [], position_pct=F("10.005"), **kw) == []
    assert O.exposure_codes("BTCUSDT", notional, F(10000), [], position_pct=F("10.00499999"), **kw) == ["position_notional_too_large"]
    assert ex.cfg.max_position_notional_pct == D("10.005")
    assert run(sc_position_exposure_one_hair_over, cfg)[0].cfg.max_position_notional_pct == D("10.00499999")
