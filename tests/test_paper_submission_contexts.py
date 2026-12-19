"""PaperExchange.submit_entry: the same submission gives the same complete outcome in every Decimal context, agrees with
the independent oracle, and is atomic (M5-G4-B-D4-B2). Inputs and exchanges are built OUTSIDE the tested context; the
outcome is captured as text (repr keeps every Decimal exponent, so even a representation change is a difference)."""
# ruff: noqa: E501, SLF001
from decimal import ROUND_CEILING, ROUND_DOWN, ROUND_FLOOR, ROUND_HALF_EVEN, ROUND_UP, Inexact, Rounded, localcontext
from decimal import Decimal as D
from fractions import Fraction as F

import pytest

import tradeplat.paper.exchange as exm
from tests import exact_oracle as O
from tests.conftest import NOW, proposal_dict
from tests.test_paper_numeric import POL, _bar
from tests.test_paper_regression import ENTRY_BAR
from tradeplat.core.schemas import MarketSnapshot, SymbolRules, TradeProposal
from tradeplat.paper.events import ContractError
from tradeplat.paper.exchange import PaperExchange, Pos
from tradeplat.paper.fills import OrderType

MODES = [ROUND_UP, ROUND_DOWN, ROUND_HALF_EVEN, ROUND_CEILING, ROUND_FLOOR]
CONTEXTS = [(p, m, t) for p in (1, 2, 3, 28, 80) for m in MODES for t in (False, True)]
LOOSE = dict(max_risk_per_trade_pct=D(100), max_position_notional_pct=D(100), max_total_exposure_pct=D(100),
             max_symbol_concentration_pct=D(100), max_correlated_exposure_pct=D(100))


def fr(x) -> F:
    return F(str(x))


def prop(**over) -> TradeProposal:
    return TradeProposal(**proposal_dict(**over))


def market(symbol="BTCUSDT", step="0.001", tick="0.1", bid="99999.9", ask="100000.0") -> MarketSnapshot:
    return MarketSnapshot(symbol=symbol, bid=D(bid), ask=D(ask), quote_volume_24h=D("1e10"),
                          rules=SymbolRules(tick_size=D(tick), step_size=D(step), min_qty=D(step), max_qty=D(1000),
                                            min_notional=D(10)))


def exchange(cfg, cash="10000", loose=False) -> PaperExchange:
    return PaperExchange(cfg.model_copy(update=LOOSE) if loose else cfg, D(cash), NOW, POL)


def canon(ex: PaperExchange, outcome) -> str:
    """Everything a submission may touch, as text."""
    return repr((outcome, sorted((k, repr(v)) for k, v in ex.orders.items()), sorted((k, repr(v)) for k, v in ex._submissions.items()),
                 [repr(e) for e in ex.risk_events], sorted(ex._event_ids.items()), sorted(ex._seen_trades),
                 sorted((k, repr(v)) for k, v in ex._lifecycles.items()), sorted(ex._rules.items()), ex.cash, ex._peak,
                 ex.halted, ex.integrity_blocked, ex._policy_fp, ex.cfg.sha256))


def outcome(decision, order):
    return (decision.model_dump(mode="json"), repr(decision.max_quantity), repr(decision.cash_required), None if order is None else repr(order))


# ---- scenarios: each returns (exchange, play); play(ex) does the work inside the tested context ------------------
def s_approved(cfg):
    p, m = prop(), market()
    return exchange(cfg), lambda ex: [outcome(*ex.submit_entry(p, m, kind=OrderType.LIMIT, now=NOW, marks={}))]


def s_market_order(cfg):
    p, m = prop(), market()
    return exchange(cfg), lambda ex: [outcome(*ex.submit_entry(p, m, kind=OrderType.MARKET, now=NOW, marks={}))]


def s_odd_step(cfg):
    p, m = prop(proposed_position_size="0.009"), market(step="0.003")
    return exchange(cfg), lambda ex: [outcome(*ex.submit_entry(p, m, kind=OrderType.LIMIT, now=NOW, marks={}))]


def s_cash_exactly_sufficient(cfg):
    p, m = prop(), market()  # 0.01 x 100000 x 1.0015 = 1001.5 exactly
    return exchange(cfg, "1001.5", loose=True), lambda ex: [outcome(*ex.submit_entry(p, m, kind=OrderType.LIMIT, now=NOW, marks={}))]


def s_cash_one_quantum_short(cfg):
    p, m = prop(), market()
    return exchange(cfg, "1001.49999999", loose=True), lambda ex: [outcome(*ex.submit_entry(p, m, kind=OrderType.LIMIT, now=NOW, marks={}))]


def _three(ex, ps, ms):
    return [outcome(*ex.submit_entry(p, m, kind=OrderType.LIMIT, now=NOW, marks={})) for p, m in zip(ps, ms, strict=True)]


def s_multiple_pending_reservations(cfg):
    ps = [prop(trade_id=f"t-0000000{i}", symbol=s) for i, s in ((1, "BTCUSDT"), (2, "ETHUSDT"), (3, "SOLUSDT"))]
    ms = [market(s) for s in ("BTCUSDT", "ETHUSDT", "SOLUSDT")]
    return exchange(cfg, "3000", loose=True), lambda ex: _three(ex, ps, ms)  # the third no longer fits: cash is reserved


def s_held_position(cfg):
    p, m = prop(trade_id="t-00000002", symbol="ETHUSDT"), market("ETHUSDT")
    ex = exchange(cfg)
    ex.on_bar(_bar(0, *ENTRY_BAR))  # a real BTC position is open after the first bar
    return ex, lambda e: [outcome(*e.submit_entry(p, m, kind=OrderType.LIMIT, now=NOW, marks={"BTCUSDT": D("100800.123456789")}))]


def s_two_held_symbols(cfg):
    ex = exchange(cfg)  # two held symbols outside the correlation group, each valued at its own mark
    ex.positions["ADAUSDT"] = Pos(qty=D("4000"), cost=D("2100"), entry_fees=D("2.1"), lifecycle_id="x1")
    ex.positions["LTCUSDT"] = Pos(qty=D("20"), cost=D("1600"), entry_fees=D("1.6"), lifecycle_id="x2")
    p, m = prop(), market()
    marks = {"ADAUSDT": D("0.5"), "LTCUSDT": D("75.123456789")}
    return ex, lambda e: [outcome(*e.submit_entry(p, m, kind=OrderType.LIMIT, now=NOW, marks=marks))]


def s_retry_same_trade_id(cfg):
    p, m = prop(), market()
    return exchange(cfg), lambda ex: [outcome(*ex.submit_entry(p, m, kind=OrderType.LIMIT, now=NOW, marks={})) for _ in range(2)]


def s_spread_too_wide(cfg):
    p, m = prop(), market(bid="99000.0", ask="100000.0")
    return exchange(cfg), lambda ex: [outcome(*ex.submit_entry(p, m, kind=OrderType.LIMIT, now=NOW, marks={}))]


def s_size_exceeds_budget(cfg):
    p, m = prop(proposed_position_size="0.041"), market()
    return exchange(cfg), lambda ex: [outcome(*ex.submit_entry(p, m, kind=OrderType.LIMIT, now=NOW, marks={}))]


def s_position_exposure(cfg):
    p, m = prop(proposed_position_size="0.030"), market()  # 3000 = 30% > 20%
    ex = PaperExchange(cfg.model_copy(update=dict(max_risk_per_trade_pct=D(100))), D(10000), NOW, POL)  # only the position limit binds
    return ex, lambda ex: [outcome(*ex.submit_entry(p, m, kind=OrderType.LIMIT, now=NOW, marks={}))]


def s_correlated_exposure(cfg):
    ex = exchange(cfg)
    ex.positions["ETHUSDT"] = Pos(qty=D("1.5"), cost=D("3000"), entry_fees=D("3"), lifecycle_id="x2")
    p, m = prop(), market()
    return ex, lambda e: [outcome(*e.submit_entry(p, m, kind=OrderType.LIMIT, now=NOW, marks={"ETHUSDT": D("3000")}))]


def s_daily_weekly_loss(cfg):
    ex = exchange(cfg)
    ex.positions["ETHUSDT"] = Pos(qty=D("1.5"), cost=D("3000"), entry_fees=D("3"), lifecycle_id="x2")
    p, m = prop(), market()
    return ex, lambda e: [outcome(*e.submit_entry(p, m, kind=OrderType.LIMIT, now=NOW, marks={"ETHUSDT": D("1500")}))]  # -750 unrealized


def s_drawdown(cfg):
    ex = exchange(cfg)
    ex._peak = D(12000)
    p, m = prop(), market()
    return ex, lambda e: [outcome(*e.submit_entry(p, m, kind=OrderType.LIMIT, now=NOW, marks={}))]


def s_halted(cfg):
    ex = exchange(cfg)
    ex.halt(now=NOW)
    p, m = prop(), market()
    return ex, lambda e: [outcome(*e.submit_entry(p, m, kind=OrderType.LIMIT, now=NOW, marks={}))]


def s_rejected_replay(cfg):
    p, m = prop(), market(bid="99000.0", ask="100000.0")
    return exchange(cfg), lambda ex: [outcome(*ex.submit_entry(p, m, kind=OrderType.LIMIT, now=NOW, marks={})) for _ in range(2)]


SCENARIOS = [s_approved, s_market_order, s_odd_step, s_cash_exactly_sufficient, s_cash_one_quantum_short,
             s_multiple_pending_reservations, s_held_position, s_two_held_symbols, s_retry_same_trade_id,
             s_spread_too_wide, s_size_exceeds_budget, s_position_exposure, s_correlated_exposure, s_daily_weekly_loss,
             s_drawdown, s_halted, s_rejected_replay]


def run(scenario, cfg, ctx=None) -> str:
    ex, play = scenario(cfg)  # built outside any tested context
    if ctx is None:
        return canon(ex, play(ex))
    prec, mode, traps = ctx
    with localcontext() as c:
        c.prec, c.rounding = prec, mode
        c.clear_flags()  # localcontext() copies the global context, flags included; measure only this workflow
        if traps:
            c.traps[Inexact] = c.traps[Rounded] = True
        before = (c.prec, c.rounding, dict(c.traps))
        result = play(ex)
        assert (c.prec, c.rounding, dict(c.traps)) == before, "the caller's context was changed"
        assert not c.flags[Inexact] and not c.flags[Rounded], "a flag leaked into the caller's context"
    return canon(ex, result)


@pytest.mark.parametrize("scenario", SCENARIOS, ids=lambda s: s.__name__)
def test_the_complete_outcome_is_identical_in_every_context(cfg, scenario):
    ref = run(scenario, cfg)
    for ctx in CONTEXTS:
        assert run(scenario, cfg, ctx) == ref, ctx


def test_the_scenarios_really_cover_both_outcomes_and_the_documented_codes(cfg):
    def result(s):
        ex, play = s(cfg)
        out = play(ex)
        return ex, out

    approved = [s for s in SCENARIOS if result(s)[1][0][0]["approved"]]
    assert {s.__name__ for s in approved} >= {"s_approved", "s_market_order", "s_odd_step", "s_cash_exactly_sufficient",
                                              "s_held_position", "s_two_held_symbols", "s_retry_same_trade_id"}
    want = {"s_cash_one_quantum_short": "insufficient_cash", "s_spread_too_wide": "spread_too_wide",
            "s_size_exceeds_budget": "size_exceeds_risk_budget", "s_position_exposure": "position_notional_too_large",
            "s_correlated_exposure": "correlated_exposure_too_high", "s_daily_weekly_loss": "daily_loss_limit_reached",
            "s_drawdown": "max_drawdown_reached", "s_halted": "kill_switch_engaged"}
    for s in SCENARIOS:
        if s.__name__ in want:
            d = result(s)[1][0][0]
            assert not d["approved"] and any(v.startswith(want[s.__name__]) for v in d["violations"]), (s.__name__, d["violations"])
    ex, out = result(s_multiple_pending_reservations)
    assert [o[0]["approved"] for o in out] == [True, True, False] and "insufficient_cash" in out[2][0]["violations"]
    ex, out = result(s_daily_weekly_loss)
    assert "weekly_loss_limit_reached" in out[0][0]["violations"]


# ---- the independent oracle: mathematical agreement, not merely "same in every context" -----------------------------
def test_an_approved_submission_agrees_with_the_oracle(cfg):
    ex, play = s_approved(cfg)
    (d, _order), = [(x[0], x[1]) for x in play(ex)]
    budget = O.risk_budget(F(10000), fr(cfg.max_risk_per_trade_pct))
    assert budget == 50
    assert fr(d["max_quantity"]) == O.max_quantity(budget, F(100000), F(99000), fr(cfg.taker_fee_rate), fr(cfg.slippage_bps), F("0.001")) == F("0.04")
    assert fr(d["cash_required"]) == O.cash_required(F("0.01"), F(100000), fr(cfg.taker_fee_rate), fr(cfg.slippage_bps)) == F("1001.5")
    assert fr(d["estimated_loss_at_stop"]) == F("0.01") * O.loss_per_unit(F(100000), F(99000), fr(cfg.taker_fee_rate), fr(cfg.slippage_bps)) == F("12.49")
    assert not O.spread_too_wide(F("99999.9"), F(100000), fr(cfg.max_spread_bps))
    entry = ex.orders["t-00000001:entry"]
    assert fr(entry.reserved_cash) == F("1001.5") and ex._reserved() == F("1001.5")
    assert F(str(ex.portfolio_snapshot({}, NOW).available_cash)) == O.free_cash(F(10000), F("1001.5"), fr(POL.quote_quantum)) == F("8998.5")


def test_rejections_agree_with_the_oracle(cfg):
    assert O.spread_too_wide(F(99000), F(100000), fr(cfg.max_spread_bps))
    ex, play = s_cash_one_quantum_short(cfg)
    play(ex)
    assert O.insufficient_cash(F("1001.5"), F("1001.49999999")) and not O.insufficient_cash(F("1001.5"), F("1001.5"))
    ex, play = s_position_exposure(cfg)
    got = play(ex)[0][0]["violations"]
    want = O.exposure_codes("BTCUSDT", F(3000), F(10000), [], groups=[set(g) for g in cfg.correlation_groups],
                            position_pct=fr(cfg.max_position_notional_pct), total_pct=fr(cfg.max_total_exposure_pct),
                            symbol_pct=fr(cfg.max_symbol_concentration_pct), correlated_pct=fr(cfg.max_correlated_exposure_pct),
                            max_positions=cfg.max_concurrent_positions)
    assert want == ["position_notional_too_large", "symbol_concentration_too_high"]  # 30% > 20% and > 25%; 30% < 35% correlated
    assert [v for v in got if v in want] == want and not any(v.startswith("correlated") for v in got)
    ex, play = s_correlated_exposure(cfg)
    got = play(ex)[0][0]["violations"]
    equity = F(10000) + F("1.5") * F(3000)
    assert O.exposure_codes("BTCUSDT", F(1000), equity, [("ETHUSDT", F(4500))], groups=[set(g) for g in cfg.correlation_groups],
                            position_pct=fr(cfg.max_position_notional_pct), total_pct=fr(cfg.max_total_exposure_pct),
                            symbol_pct=fr(cfg.max_symbol_concentration_pct), correlated_pct=fr(cfg.max_correlated_exposure_pct),
                            max_positions=cfg.max_concurrent_positions) == ["correlated_exposure_too_high"] == [v for v in got if v.startswith("correlated")]
    ex, play = s_daily_weekly_loss(cfg)
    snap = ex.portfolio_snapshot({"ETHUSDT": D("1500")}, NOW)
    equity = F(10000) + F("1.5") * F(1500)  # cash 10000 + position value
    unreal = F("1.5") * F(1500) - F(3000)
    assert fr(snap.equity) == equity and fr(snap.positions[0].unrealized_pnl) == unreal == -750
    assert O.loss_codes(equity, equity, F(0), F(0), unreal, daily_pct=fr(cfg.max_daily_loss_pct), weekly_pct=fr(cfg.max_weekly_loss_pct),
                        drawdown_pct=fr(cfg.max_drawdown_pct)) == ["daily_loss_limit_reached", "weekly_loss_limit_reached"]
    ex, play = s_multiple_pending_reservations(cfg)
    out = play(ex)
    reserved = sum((O.reservation(fr(o.reserved_cash), fr(o.remaining), fr(o.qty)) for o in ex.orders.values() if o.side.name == "BUY"), F(0))
    assert reserved == ex._reserved() == F("2003.0") and len(out) == 3
    assert O.insufficient_cash(F("1001.5"), O.free_cash(F(3000), reserved, fr(POL.quote_quantum)))  # 996.99999999.. < 1001.5


# ---- atomicity and idempotence ---------------------------------------------------------------------------------------
def test_a_retry_creates_nothing_new_and_returns_the_same_order(cfg):
    ex, _ = s_approved(cfg)
    p, m = prop(), market()
    d1, o1 = ex.submit_entry(p, m, kind=OrderType.LIMIT, now=NOW, marks={})
    state = canon(ex, None)
    d2, o2 = ex.submit_entry(p, m, kind=OrderType.LIMIT, now=NOW, marks={})
    assert canon(ex, None) == state and o2 is o1 and d2 == d1 and d2 is not ex._submissions[p.trade_id].decision


def test_a_rejected_retry_records_no_second_event(cfg):
    ex, _ = s_spread_too_wide(cfg)
    p, m = prop(), market(bid="99000.0", ask="100000.0")
    ex.submit_entry(p, m, kind=OrderType.LIMIT, now=NOW, marks={})
    assert len(ex.risk_events) == 1 and not ex.orders
    state = canon(ex, None)
    d, o = ex.submit_entry(p, m, kind=OrderType.LIMIT, now=NOW, marks={})
    assert o is None and not d.approved and len(ex.risk_events) == 1 and canon(ex, None) == state


def test_a_conflicting_trade_id_raises_and_changes_nothing(cfg):
    ex, _ = s_approved(cfg)
    ex.submit_entry(prop(), market(), kind=OrderType.LIMIT, now=NOW, marks={})
    state = canon(ex, None)
    with pytest.raises(ContractError):
        ex.submit_entry(prop(proposed_position_size="0.011"), market(), kind=OrderType.LIMIT, now=NOW, marks={})
    assert canon(ex, None) == state


def test_a_failed_evaluation_leaves_the_trade_id_reusable(cfg, monkeypatch):
    ex, _ = s_approved(cfg)
    state = canon(ex, None)
    with monkeypatch.context() as mp:
        mp.setattr(exm, "evaluate", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
        with pytest.raises(RuntimeError):
            ex.submit_entry(prop(), market(), kind=OrderType.LIMIT, now=NOW, marks={})
    assert canon(ex, None) == state and "t-00000001" not in ex._submissions and "t-00000001" not in ex._seen_trades
    d, o = ex.submit_entry(prop(), market(), kind=OrderType.LIMIT, now=NOW, marks={})
    assert d.approved and o is not None


class _Boom(dict):
    def __setitem__(self, k, v):
        raise KeyboardInterrupt


@pytest.mark.parametrize("target", ["_lifecycles", "_submissions"])
def test_a_commit_failure_restores_every_registry(cfg, target):
    ex, _ = s_approved(cfg)
    state = canon(ex, None)
    setattr(ex, target, _Boom())
    with pytest.raises(KeyboardInterrupt):
        ex.submit_entry(prop(), market(), kind=OrderType.LIMIT, now=NOW, marks={})
    setattr(ex, target, {})  # the stand-in is swapped for an empty dict, which is what the registry held before
    assert not ex.orders and not ex._seen_trades and not ex._rules and not ex.risk_events
    assert canon(ex, None) == state
    d, o = ex.submit_entry(prop(), market(), kind=OrderType.LIMIT, now=NOW, marks={})
    assert d.approved and o is not None


def test_a_rejection_commit_failure_restores_the_event_registry(cfg, monkeypatch):
    ex, _ = s_spread_too_wide(cfg)
    state = canon(ex, None)
    ex._submissions = _Boom()
    with pytest.raises(KeyboardInterrupt):
        ex.submit_entry(prop(), market(bid="99000.0", ask="100000.0"), kind=OrderType.LIMIT, now=NOW, marks={})
    ex._submissions = {}
    assert not ex.risk_events and not ex._event_ids and canon(ex, None) == state


def test_a_second_entry_on_a_symbol_with_a_pending_entry_is_refused_not_reserved(cfg):
    ex, _ = s_approved(cfg)
    ex.submit_entry(prop(), market(), kind=OrderType.LIMIT, now=NOW, marks={})
    d, o = ex.submit_entry(prop(trade_id="t-00000009"), market(), kind=OrderType.LIMIT, now=NOW, marks={})
    assert o is None and not d.approved and "entry_order_already_pending" in d.violations
    assert ex._reserved() == F("1001.5") and "t-00000009" not in ex._seen_trades and len(ex.risk_events) == 1
