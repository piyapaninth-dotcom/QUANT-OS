import random
from datetime import timedelta
from decimal import Decimal as D
from decimal import localcontext
from fractions import Fraction

import pytest

from tests.conftest import NOW, proposal_dict
from tradeplat.core.decimals import fits_exact_decimal
from tradeplat.core.schemas import MarketSnapshot, SymbolRules, TradeProposal
from tradeplat.paper.events import ContractError, EventType
from tradeplat.paper.exchange import PaperExchange
from tradeplat.paper.fills import Bar, OrderType, Side
from tradeplat.paper.ledger import FEES
from tradeplat.paper.numeric import NumericError, NumericPolicy, require_multiple, to_decimal

H = timedelta(hours=1)
POL = NumericPolicy(D("1e-8"), D("1e9"), D("1e9"), D("1e12"))  # test-only values
FEE, SLIP, TICK = D("0.001"), D("5"), D("1e-8")


def test_vectors_v1_to_v3_hand_checked():
    px = POL.fill_price(Side.BUY, D("100000.12345678"), SLIP, TICK, True)
    g = POL.gross(Side.BUY, D("0.00123457"), px)  # exact 123.5188809922468907 rounds UP
    fee = POL.fee(g, FEE)
    assert (px, g, fee) == (D("100050.12351851"), D("123.51888100"), D("0.12351889"))
    px2 = POL.fill_price(Side.SELL, D("101000.5"), SLIP, TICK, True)
    g2 = POL.gross(Side.SELL, D("0.0005"), px2)  # exact 50.474999875 rounds DOWN
    r2 = POL.removed_cost(g, D("0.0005"), D("0.00123457"))  # exact 50.0250617623950... rounds UP
    assert (px2, g2, r2, g2 - r2) == (D("100949.99975"), D("50.47499987"), D("50.02506177"), D("0.44993810"))
    cost = g - r2
    px3 = POL.fill_price(Side.SELL, D("99000.25"), SLIP, TICK, True)
    g3 = POL.gross(Side.SELL, D("0.00073457"), px3)
    assert POL.removed_cost(cost, D("0.00073457"), D("0.00073457")) == cost == D("73.49381923")
    assert g3 - cost == D("-0.80756690")


def test_non_power_of_ten_increments_and_no_floats():
    require_multiple(D("100.25"), D("0.25"), "price")
    require_multiple(D("0.0015"), D("0.0005"), "qty")
    for x, unit in ((D("100.30"), D("0.25")), (D("0.0012"), D("0.0005"))):
        with pytest.raises(NumericError):
            require_multiple(x, unit, "x")
    # slipped buy price rounds UP to the next 0.25, a sell DOWN: 100 x 1.0005 = 100.05 -> 100.25; 100 x 0.9995 -> 99.75
    assert POL.fill_price(Side.BUY, D("100"), SLIP, D("0.25"), True) == D("100.25")
    assert POL.fill_price(Side.SELL, D("100"), SLIP, D("0.25"), True) == D("99.75")
    for bad in (1.5, "1", None, True):
        with pytest.raises(NumericError):
            POL.gross(Side.BUY, bad, D(1))  # type: ignore[arg-type]
    for bad in (D("NaN"), D("Infinity")):
        with pytest.raises(NumericError):
            POL.fee(bad, FEE)


def test_overflow_is_refused_not_rounded():
    with pytest.raises(NumericError):
        POL.gross(Side.BUY, D("1000000"), D("1000.00000001"))  # 1000000.00000001 x 1000 > max_notional 1e9
    assert POL.gross(Side.BUY, D("1000000"), D("1000")) == D("1000000000")  # exactly the maximum is allowed
    with pytest.raises(NumericError):
        POL.check_initial_cash(D("1000000000.00000001"))
    for bad in (D("1e-19"), D("0.5"), D("5e-9")):
        with pytest.raises(NumericError):
            NumericPolicy(bad, D(1), D(1), D(1))
    with pytest.raises(NumericError):
        NumericPolicy(D("1e-8"), D(1), D(1), D("1e21"))  # beyond the 20 integer digits / 28-digit ledger sums


def test_conversion_is_exact_and_context_independent():
    assert to_decimal(Fraction(1, 8)) == D("0.125") and to_decimal(Fraction(-7, 5)) == D("-1.4")
    with pytest.raises(NumericError):
        to_decimal(Fraction(1, 3))
    results = []
    for prec in (5, 28, 60):
        with localcontext() as c:
            c.prec = prec
            px = POL.fill_price(Side.BUY, D("100000.12345678"), SLIP, TICK, True)
            g = POL.gross(Side.BUY, D("0.00123457"), px)
            results.append((px, g, POL.fee(g, FEE), POL.removed_cost(g, D("0.0005"), D("0.00123457"))))
    assert results[0] == results[1] == results[2]
    assert all(str(v) == str(results[0][i]) for r in results for i, v in enumerate(r))  # same bytes too


def test_cost_removal_conserves_lifetime_cost_for_adversarial_splits():
    rnd = random.Random(7)  # noqa: S311 - deterministic test data, not security
    for _ in range(2000):
        n = rnd.randint(1, 10**9)
        qty, cost = D(n) * D("1e-8"), D(rnd.randint(1, 10**14)) * D("1e-8")
        cuts = sorted({rnd.randint(1, n) for _ in range(rnd.randint(0, 5))} | {n})
        left_q, left_c, removed_sum, prev = qty, cost, D(0), 0
        for c in cuts:
            sold = D(c - prev) * D("1e-8")
            prev = c
            r = POL.removed_cost(left_c, sold, left_q)
            assert 0 <= r <= left_c
            left_q, left_c, removed_sum = left_q - sold, left_c - r, removed_sum + r
        assert left_q == 0 and left_c == 0 and removed_sum == cost


def _bar(i, o, h, lo, c, v="100"):
    t = NOW + i * H
    return Bar("BTCUSDT", "1h", t, t + H, D(o), D(h), D(lo), D(c), D(v), True)


def _market(step="0.00000001", tick="0.00000001"):
    return MarketSnapshot(symbol="BTCUSDT", bid=D("99999.9"), ask=D("100000.0"), quote_volume_24h=D("1e10"),
                          rules=SymbolRules(tick_size=D(tick), step_size=D(step), min_qty=D(step), max_qty=D(1000),
                                            min_notional=D(10)))


def test_eight_decimal_lifecycle_posts_only_representable_amounts(cfg):
    ex = PaperExchange(cfg, D(10_000), NOW, POL)
    over = dict(proposed_entry="100000.12345678", proposed_stop_loss="99000.12345678",
                proposed_take_profit="103000.12345678", proposed_position_size="0.00123457")
    d, o = ex.submit_entry(TradeProposal(**proposal_dict(**over)), _market(), kind=OrderType.MARKET, now=NOW,
                           marks={})
    assert d.approved and o is not None
    ex.on_bar(_bar(0, "100000.12345678", "101000", "99900", "100800"))
    ex.on_bar(_bar(1, "101000", "101500", "98000", "99000"))  # stop-loss
    amounts = [x.debit or x.credit for e in ex.ledger.entries for x in e.lines]
    assert all(fits_exact_decimal(a) and a == a.quantize(D("1e-8")) for a in amounts)
    assert ex.ledger.is_balanced() and ex.reconcile() == [] and ex.positions["BTCUSDT"].cost == 0


def test_numeric_overflow_leaves_no_half_applied_fill_and_halts(cfg):
    tiny = NumericPolicy(D("1e-8"), D("1e9"), D("100"), D("1e12"))  # max fill value 100: the entry fill is too big
    ex = PaperExchange(cfg, D(10_000), NOW, tiny)
    ex.submit_entry(TradeProposal(**proposal_dict()), _market("0.001", "0.1"), kind=OrderType.LIMIT, now=NOW,
                    marks={})
    before = (ex.cash, len(ex.ledger.entries), dict(ex.positions))
    with pytest.raises(NumericError):
        ex.on_bar(_bar(0, "100500", "101000", "99900", "100800"))
    assert (ex.cash, len(ex.ledger.entries)) == before[:2] and not ex.fills and ex.halted
    entry = ex.orders["t-00000001:entry"]
    assert entry.filled_qty == 0 and sum(q.qty for q in ex.positions.values()) == 0


def test_failure_after_ledger_post_rolls_back_whole_bar_and_retry_applies_once(cfg, monkeypatch):
    import tradeplat.paper.exchange as mod

    ex = PaperExchange(cfg, D(10_000), NOW, POL)
    ex.submit_entry(TradeProposal(**proposal_dict()), _market("0.001", "0.1"), kind=OrderType.LIMIT, now=NOW, marks={})
    held = lambda: sum(q.qty for q in ex.positions.values())  # noqa: E731
    snap = (ex.cash, len(ex.ledger.entries), held(), ex.orders["t-00000001:entry"].filled_qty)
    real = mod.Fill

    def boom(*a, **k):  # runs after ledger.post and the position update: the worst boundary
        raise RuntimeError("injected")

    monkeypatch.setattr(mod, "Fill", boom)
    bar = _bar(0, "100500", "101000", "99900", "100800")
    with pytest.raises(RuntimeError):
        ex.on_bar(bar)
    assert (ex.cash, len(ex.ledger.entries), sum(q.qty for q in ex.positions.values()),
            ex.orders["t-00000001:entry"].filled_qty) == snap
    assert not ex.fills and not ex.halted  # a programming error is not a numeric halt
    monkeypatch.setattr(mod, "Fill", real)
    assert len(ex.on_bar(bar)) == 1 and len(ex.fills) == 1 and ex.on_bar(bar) == []
    assert ex.ledger.is_balanced() and ex.reconcile() == []


def test_reconcile_flags_a_different_numeric_policy(cfg):
    ex = PaperExchange(cfg, D(10_000), NOW, POL)
    over = dict(proposed_entry="100000.12345678", proposed_stop_loss="99000.12345678",
                proposed_take_profit="103000.12345678", proposed_position_size="0.00123457")
    ex.submit_entry(TradeProposal(**proposal_dict(**over)), _market(), kind=OrderType.MARKET, now=NOW, marks={})
    ex.on_bar(_bar(0, "100000.12345678", "101000", "99900", "100800"))
    assert ex.fills and ex.reconcile() == []
    ex.policy = NumericPolicy(D("1e-2"), D("1e9"), D("1e9"), D("1e12"))  # coarser quantum: replay must disagree
    assert ex.reconcile() != []


def _setup(cfg, policy=POL):
    ex = PaperExchange(cfg, D(10_000), NOW, policy)
    _, order = ex.submit_entry(TradeProposal(**proposal_dict()), _market("0.001", "0.1"), kind=OrderType.LIMIT,
                               now=NOW, marks={})
    return ex, order


def test_policy_identity_is_checked_even_when_amounts_agree(cfg):
    ex, _ = _setup(cfg)
    ex.on_bar(_bar(0, "100500", "101000", "99900", "100800"))  # round amounts: identical under a coarser quantum
    ex.policy = NumericPolicy(D("1e-2"), D("1e9"), D("1e9"), D("1e12"))
    assert ex.reconcile() == ["numeric: policy_mismatch"]
    assert POL.fingerprint == NumericPolicy(D("1e-8"), D("1e9"), D("1e9"), D("1e12")).fingerprint
    assert POL.fingerprint != ex.policy.fingerprint


def test_rollback_keeps_caller_references_live_and_restores_every_field(cfg, monkeypatch):
    import tradeplat.paper.exchange as mod

    ex, order = _setup(cfg)
    pos = ex.positions.setdefault("BTCUSDT", mod.Pos())
    state = (dict(vars(order)), (pos.qty, pos.cost), len(ex.ledger.entries), list(ex._bars), list(ex.risk_events),
             dict(ex._event_ids),
             ex.halted)
    monkeypatch.setattr(mod, "Fill", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("injected")))
    with pytest.raises(RuntimeError):
        ex.on_bar(_bar(0, "100500", "101000", "99900", "100800"))
    assert ex.orders[order.order_id] is order and ex.positions["BTCUSDT"] is pos  # live handles, not copies
    assert (dict(vars(order)), (pos.qty, pos.cost), len(ex.ledger.entries), list(ex._bars), list(ex.risk_events),
             dict(ex._event_ids),
            ex.halted) == state


def test_cumulative_balance_overflow_refuses_without_mutation(cfg):
    tight = NumericPolicy(D("1e-8"), D("10000"), D("10000"), D("10020"))  # the take-profit would lift cash past 10020
    ex, order = _setup(cfg, tight)
    ex.on_bar(_bar(0, "100500", "101000", "99900", "100800"))
    state = (ex.cash, len(ex.ledger.entries), len(ex.fills), sum(q.qty for q in ex.positions.values()))
    with pytest.raises(NumericError):
        ex.on_bar(_bar(1, "104000", "104500", "103500", "104200"))
    assert (ex.cash, len(ex.ledger.entries), len(ex.fills), sum(q.qty for q in ex.positions.values())) == state
    assert ex.halted and ex.reconcile() == []


def test_ambient_rounding_mode_and_traps_do_not_change_results(cfg):
    import decimal

    def run(rounding):
        ex, _ = _setup(cfg)  # the M4 risk engine divides inexactly, so only the exchange's own bar work is trapped
        with localcontext() as c:
            if rounding:
                c.rounding, c.traps[decimal.Inexact], c.traps[decimal.Rounded] = rounding, True, True
            ex.on_bar(_bar(0, "100500", "101000", "99900", "100800"))
            ex.on_bar(_bar(1, "104000", "104500", "103500", "104200"))
            return [(f.price, f.qty, f.fee) for f in ex.fills], ex.cash, ex.reconcile()

    base = run(None)
    for rounding in (decimal.ROUND_UP, decimal.ROUND_DOWN, decimal.ROUND_CEILING, decimal.ROUND_FLOOR):
        assert run(rounding) == base


def test_a_bar_never_produces_more_than_one_fill_per_symbol(cfg):
    rng = random.Random(11)  # noqa: S311
    for _ in range(300):
        ex, _ = _setup(cfg)
        for i in range(6):
            o = rng.uniform(98_000, 105_000)
            hi, lo = o + rng.uniform(0, 4_000), o - rng.uniform(0, 4_000)
            fills = ex.on_bar(_bar(i, f"{o:.2f}", f"{hi:.2f}", f"{lo:.2f}", f"{(hi + lo) / 2:.2f}",
                                   v=str(rng.choice([0.02, 0.05, 0.4, 100]))))
            assert len(fills) <= 1


def test_halt_cancels_pending_entry_so_it_never_fills(cfg):
    ex, order = _setup(cfg)
    ex.halt(now=NOW)
    assert order.status.value == "CANCELED"
    assert all(o.status.value == "CANCELED" for o in ex.orders.values())  # nothing was bought: exits have no purpose
    assert ex.on_bar(_bar(0, "100500", "101000", "99900", "100800")) == [] and not ex.fills


def test_halt_after_partial_entry_keeps_position_and_protection(cfg):
    ex, order = _setup(cfg)
    ex.on_bar(_bar(0, "100500", "101000", "99900", "100800", v="0.03"))  # capacity 0.003 of 0.010: partial
    held = ex.positions["BTCUSDT"].qty
    assert 0 < held < order.qty
    ex.halt(now=NOW)
    ex.halt(now=NOW)  # repeated halt changes nothing
    assert order.status.value == "CANCELED"
    live = {o.kind for o in ex.orders.values() if o.status.value == "OPEN"}
    assert live == {OrderType.STOP_LOSS, OrderType.TAKE_PROFIT}
    ex.on_bar(_bar(1, "100800", "101000", "99000", "100000", v="100"))  # would have bought the remainder
    assert ex.positions["BTCUSDT"].qty <= held
    assert sum(f.qty for f in ex.fills if f.side is Side.BUY) == held


def test_halt_does_not_stop_a_manual_close_or_the_stop(cfg):
    ex, _ = _setup(cfg)
    ex.on_bar(_bar(0, "100500", "101000", "99900", "100800"))
    ex.halt(now=NOW)
    ex.on_bar(_bar(1, "100800", "101000", "98000", "98500"))  # stop-loss level 99000 is hit
    assert ex.positions["BTCUSDT"].qty == 0 and ex.fills[-1].side is Side.SELL


def test_numeric_halt_cancels_the_pending_entry_on_the_next_bar(cfg):
    tiny = NumericPolicy(D("1e-8"), D("1e9"), D("100"), D("1e12"))
    ex, order = _setup(cfg, tiny)
    with pytest.raises(NumericError):
        ex.on_bar(_bar(0, "100500", "101000", "99900", "100800"))
    assert ex.halted and order.status.value == "CANCELED"  # rolled back, then cancelled at once: no live entry
    ex.on_bar(_bar(1, "100500", "101000", "99900", "100800"))
    assert not ex.fills and not any(o.status.value == "OPEN" for o in ex.orders.values())


def test_gap_open_entry_beyond_stop_risk_is_refused_and_recorded_once(cfg):
    ex, order = _setup(cfg)
    ex.orders[order.order_id].kind = OrderType.MARKET  # a market entry fills at the next open, wherever it is
    ex.orders[order.order_id].price = None
    bar = _bar(0, "108000", "109000", "107000", "108500")  # approved at 100000, opens 8% higher: stop 99000 is far
    assert ex.on_bar(bar) == []
    assert not ex.fills and order.status.value == "CANCELED"
    assert all(o.status.value == "CANCELED" for o in ex.orders.values())  # nothing was bought: no exits needed
    [ev] = ex.risk_events[-1:]
    assert ev.stage == "execution" and ev.bar_key == bar.key and "stop_risk_exceeds_budget" in ev.violations
    assert list(ev.violations) == sorted(ev.violations)
    n = len(ex.risk_events)
    assert ex.on_bar(bar) == [] and len(ex.risk_events) == n  # replay creates no second event
    assert ex.ledger.is_balanced() and ex.cash == D(10_000) and ex.reconcile() == []


def test_approved_entry_at_the_approved_price_is_not_refused(cfg):
    ex, order = _setup(cfg)
    assert len(ex.on_bar(_bar(0, "100500", "101000", "99900", "100800"))) == 1
    assert all(e.stage == "submission" for e in ex.risk_events)


def test_exits_are_never_risk_refused(cfg):
    ex, _ = _setup(cfg)
    ex.on_bar(_bar(0, "100500", "101000", "99900", "100800"))
    ex.on_bar(_bar(1, "90000", "90500", "88000", "89000"))  # gaps far through the 99000 stop: loses well over budget
    assert ex.positions["BTCUSDT"].qty == 0 and ex.fills[-1].side is Side.SELL
    assert ex.fills[-1].price <= D("90000")  # filled at the gap open, never refused


def test_failure_after_a_refusal_rolls_the_risk_event_back_too(cfg, monkeypatch):
    ex, order = _setup(cfg)
    order.kind, order.price = OrderType.MARKET, None
    bar = _bar(0, "108000", "109000", "107000", "108500")
    real_cancel = ex.cancel
    monkeypatch.setattr(ex, "cancel", lambda _id, *a, **k: (_ for _ in ()).throw(RuntimeError("injected")))
    with pytest.raises(RuntimeError):
        ex.on_bar(bar)
    assert ex.risk_events == [] and order.status.value == "OPEN"
    assert ex._event_ids == {}  # the event WAS recorded before the failure; list and index both went back
    monkeypatch.setattr(ex, "cancel", real_cancel)
    ex.on_bar(bar)
    assert len(ex.risk_events) == 1 and order.status.value == "CANCELED"
    assert ex._event_ids == {ex.risk_events[0].event_id: ex.risk_events[0].fingerprint}


def _submit(ex, size="0.010", mkt=None, now=NOW, **kw):
    return ex.submit_entry(TradeProposal(**proposal_dict(proposed_position_size=size, **kw)),
                           mkt or _market("0.001", "0.1"), kind=OrderType.LIMIT, now=now, marks={})


def _spy_evaluate(monkeypatch):
    import tradeplat.paper.exchange as mod

    calls, real = [], mod.evaluate
    monkeypatch.setattr(mod, "evaluate", lambda *a, **k: calls.append(1) or real(*a, **k))
    return calls


def test_accepted_retry_returns_the_original_without_deciding_again(cfg, monkeypatch):
    ex = PaperExchange(cfg, D(10_000), NOW, POL)
    d1, o1 = _submit(ex)
    calls = _spy_evaluate(monkeypatch)
    later = NOW + timedelta(hours=5)
    d2, o2 = _submit(ex, now=later, mkt=_market("0.001", "0.1"))  # new clock: the original still answers
    assert o2 is o1 and d2 == d1 and d2.evaluated_at == d1.evaluated_at and not calls
    assert len(ex.orders) == 3 and ex.risk_events == []
    ex.cancel(o1.order_id, action_id="a", at=NOW, actor="test")  # the order moves on; the decision stays historical
    d3, o3 = _submit(ex)
    assert o3 is o1 and o3.status.value == "CANCELED" and d3.approved and len(ex.orders) == 3


def test_rejected_retry_stays_rejected_with_one_event_even_if_the_market_improves(cfg, monkeypatch):
    ex = PaperExchange(cfg, D(10_000), NOW, POL)
    d1, o1 = _submit(ex, size="5")
    assert o1 is None and not d1.approved and len(ex.risk_events) == 1
    assert set(ex._event_ids) == {ex.risk_events[0].event_id}
    calls = _spy_evaluate(monkeypatch)
    d2, o2 = _submit(ex, size="5", now=NOW + timedelta(hours=1))
    assert o2 is None and d2 == d1 and not calls and len(ex.risk_events) == 1 and not ex.orders


def test_same_trade_id_with_different_content_is_refused_and_changes_nothing(cfg):
    ex = PaperExchange(cfg, D(10_000), NOW, POL)
    _submit(ex)
    before = (list(ex.orders), list(ex.risk_events), dict(ex._event_ids), set(ex._seen_trades))
    for change in ({"size": "0.011"}, {"approval_status": "APPROVED"}, {"risk_validation_status": "APPROVED"},
                   {"news_context": "other"}):
        with pytest.raises(ContractError):
            _submit(ex, **change)
    assert (list(ex.orders), list(ex.risk_events), dict(ex._event_ids), set(ex._seen_trades)) == before


def test_a_failed_evaluation_does_not_reserve_the_trade_id(cfg, monkeypatch):
    import tradeplat.paper.exchange as mod

    ex = PaperExchange(cfg, D(10_000), NOW, POL)
    real = mod.evaluate
    monkeypatch.setattr(mod, "evaluate", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("injected")))
    with pytest.raises(RuntimeError):
        _submit(ex)
    assert not ex._submissions and not ex.orders
    monkeypatch.setattr(mod, "evaluate", real)
    assert _submit(ex)[1] is not None


class _FailingSubmissions(dict):
    def __setitem__(self, key, value):
        raise RuntimeError("injected at the last write")


@pytest.mark.parametrize("size", ["0.010", "5"])  # an accepted and a rejected submission
def test_commit_failure_leaves_no_trace_and_a_retry_succeeds(cfg, size):
    ex = PaperExchange(cfg, D(10_000), NOW, POL)
    ex._submissions = _FailingSubmissions()
    with pytest.raises(RuntimeError):
        _submit(ex, size=size)  # fails AFTER the event, orders, seen-trade set and rules were written
    assert not ex.orders and not ex.risk_events and not ex._event_ids and not ex._seen_trades and not ex._rules
    ex._submissions = {}
    d, o = _submit(ex, size=size)
    assert (o is not None) == d.approved and len(ex.risk_events) == (0 if d.approved else 1)


class _FailOn(dict):
    """A dict that fails on its nth write, so each write boundary of a submission can be hit one at a time."""

    def __init__(self, data, nth):
        super().__init__(data)
        self.nth, self.writes = nth, 0

    def __setitem__(self, key, value):
        self.writes += 1
        if self.writes == self.nth:
            raise RuntimeError("injected")
        super().__setitem__(key, value)


class _FailSet(set):
    def add(self, item):
        raise RuntimeError("injected")


def _everything(ex):
    return (list(ex.orders), [dict(vars(o)) for o in ex.orders.values()], list(ex.risk_events), dict(ex._event_ids),
            set(ex._seen_trades), dict(ex._rules), dict(ex._submissions), dict(ex._lifecycles), ex._reserved())


@pytest.mark.parametrize(("size", "target", "nth"), [
    ("0.010", "orders", 1), ("0.010", "orders", 2), ("0.010", "orders", 3),  # entry, stop, take-profit writes
    ("0.010", "seen", 0), ("0.010", "rules", 1), ("0.010", "submissions", 1), ("0.010", "lifecycles", 1),
    ("5", "event", 0), ("5", "submissions", 1)])
def test_a_failure_at_any_write_boundary_restores_everything(cfg, monkeypatch, size, target, nth):
    import tradeplat.paper.exchange as mod

    ex = PaperExchange(cfg, D(10_000), NOW, POL)
    before = _everything(ex)
    if target == "event":
        monkeypatch.setattr(mod, "record", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("injected")))
    elif target == "seen":
        ex._seen_trades = _FailSet()
    else:
        attr = "orders" if target == "orders" else "_" + target
        setattr(ex, attr, _FailOn(getattr(ex, attr), nth))
    with pytest.raises(RuntimeError):
        _submit(ex, size=size)
    ex.orders, ex._rules, ex._submissions = dict(ex.orders), dict(ex._rules), dict(ex._submissions)
    ex._lifecycles = dict(ex._lifecycles)
    ex._seen_trades = set(ex._seen_trades)
    assert _everything(ex) == before
    monkeypatch.undo()
    assert _submit(ex, size=size)  # and the same trade id can be submitted again


def test_a_failed_submission_restores_an_existing_symbol_rule(cfg):
    ex = PaperExchange(cfg, D(10_000), NOW, POL)
    _, first = _submit(ex)  # rules for BTCUSDT: tick 0.1, step 0.001
    ex.cancel(first.order_id, action_id="a", at=NOW, actor="test")
    old = dict(ex._rules)
    ex._submissions = _FailOn(ex._submissions, 1)
    with pytest.raises(RuntimeError):
        _submit(ex, mkt=_market("0.01", "1"), trade_id="t-00000002")  # would overwrite the rule: step 0.01, tick 1
    assert ex._rules == old and "t-00000002:entry" not in ex.orders and "t-00000002" not in ex._seen_trades


def test_the_decision_in_the_registry_cannot_be_changed_through_returned_objects(cfg):
    ex = PaperExchange(cfg, D(10_000), NOW, POL)
    for size in ("5", "0.010"):
        trade = {"trade_id": "t-00000009" if size == "5" else "t-00000001"}
        d1, _ = _submit(ex, size=size, **trade)
        original = d1.model_copy(deep=True)
        d1.violations.append("tampered")
        d1.approved = not d1.approved  # the first caller scribbles on what it was given
        d2, _ = _submit(ex, size=size, **trade)
        assert d2 == original and "tampered" not in d2.violations
        d2.violations.append("tampered again")
        assert _submit(ex, size=size, **trade)[0] == original
        assert d2.evaluated_at == original.evaluated_at
        assert d2.violations[:len(original.violations)] == original.violations


def test_proposal_identity_edges(cfg):
    from tradeplat.paper.events import proposal_fingerprint

    base = proposal_dict()
    shifted = {k: v + timedelta(seconds=1) for k, v in base["data_timestamps"].items()}
    assert proposal_fingerprint(TradeProposal(**{**base, "data_timestamps": shifted})) != proposal_fingerprint(
        TradeProposal(**base))  # a genuinely different instant is a different proposal
    with pytest.raises(ValueError):
        TradeProposal(**{**base, "confidence_score": float("nan")})  # refused before it can be hashed


def _fee_scenario(cfg):
    """Entry bought in two partial fills, then a manual close sold in two partial fills."""
    ex = PaperExchange(cfg, D(10_000), NOW, POL)
    d, order = ex.submit_entry(TradeProposal(**proposal_dict(proposed_position_size="0.010",
                                                             proposed_take_profit="130000")),
                               _market("0.001", "0.1"), kind=OrderType.MARKET, now=NOW, marks={})
    ex.on_bar(_bar(0, "100000", "100500", "99500", "100200", v="0.04"))  # cap 0.004
    ex.on_bar(_bar(1, "100200", "100500", "99500", "100200", v="0.04"))  # another 0.004
    ex.close_position("BTCUSDT", NOW + 2 * H, action_id=str(NOW + 2 * H), actor="t")  # cancels the 0.002 remainder
    ex.on_bar(_bar(2, "100300", "100500", "99500", "100200", v="0.03"))  # sells 0.003
    ex.on_bar(_bar(3, "100300", "100500", "99500", "100200", v="5"))  # sells the rest
    return ex, d, order


def test_fee_pool_follows_partial_entries_and_exits_and_conserves(cfg):
    from fractions import Fraction

    ex, _, _ = _fee_scenario(cfg)
    buys = [f for f in ex.fills if f.side is Side.BUY]
    sells = [f for f in ex.fills if f.side is Side.SELL]
    assert [f.qty for f in buys] == [D("0.004"), D("0.004")] and [f.qty for f in sells] == [D("0.003"), D("0.005")]
    # replay the pool by hand: add each entry fee, then take the held share (exact proportion, rounded up)
    pool = buys[0].fee + buys[1].fee
    exact_left = Fraction(pool) * Fraction(5, 8)  # 0.005 of 0.008 stays after the first exit
    left = D(-(-exact_left * 10**8 // 1)) / 10**8  # ceil to the 1e-8 quantum
    share = pool - left
    pos = ex.positions["BTCUSDT"]
    assert pos.qty == 0 and pos.entry_fees == 0  # the last exit takes whatever is left: no dust
    assert share + left == pool == buys[0].fee + buys[1].fee  # attributed + held = posted, once
    assert ex.ledger.balance(FEES) == sum((f.fee for f in ex.fills), D(0))  # the ledger was never touched by it
    assert ex.reconcile() == []


def test_the_pool_after_the_first_partial_exit_is_the_rounded_up_share(cfg):
    from fractions import Fraction

    # a scenario stopped after the first partial exit
    ex2 = PaperExchange(cfg, D(10_000), NOW, POL)
    ex2.submit_entry(TradeProposal(**proposal_dict(proposed_position_size="0.010", proposed_take_profit="130000")),
                     _market("0.001", "0.1"), kind=OrderType.MARKET, now=NOW, marks={})
    ex2.on_bar(_bar(0, "100000", "100500", "99500", "100200", v="0.04"))
    ex2.on_bar(_bar(1, "100200", "100500", "99500", "100200", v="0.04"))
    pool = sum((f.fee for f in ex2.fills), D(0))
    assert ex2.positions["BTCUSDT"].entry_fees == pool  # two entry fees, none attributed away yet
    ex2.close_position("BTCUSDT", NOW + 2 * H, action_id=str(NOW + 2 * H), actor="t")
    ex2.on_bar(_bar(2, "100300", "100500", "99500", "100200", v="0.03"))
    exact_left = Fraction(pool) * Fraction(5, 8)
    expected = D(-(-exact_left * 10**8 // 1)) / 10**8
    assert ex2.positions["BTCUSDT"].qty == D("0.005") and ex2.positions["BTCUSDT"].entry_fees == expected
    assert ex2.reconcile() == []
    ex2.positions["BTCUSDT"].entry_fees += D("1e-8")  # a pool that is off by one quantum on an OPEN position
    assert any("positions: " in p for p in ex2.reconcile())


def test_lifecycle_evidence_is_fixed_at_submission_and_survives_everything(cfg):
    from dataclasses import FrozenInstanceError

    ex, decision, order = _fee_scenario(cfg)
    life = ex._lifecycles[order.order_id]
    assert (life.symbol, life.submission_equity, life.submission_budget, life.submitted_at) == (
        "BTCUSDT", D(10_000), D("50"), NOW)
    assert life.risk_config_sha256 == decision.risk_config_sha256
    assert ex.cash != D(10_000) and ex.positions["BTCUSDT"].qty == 0  # equity moved and the trade is closed
    assert ex._lifecycles == {order.order_id: life}  # still exactly what was approved
    with pytest.raises(FrozenInstanceError):
        life.submission_budget = D(1)  # type: ignore[misc]


def test_each_buy_fill_keeps_the_exact_budget_that_authorized_it(cfg, monkeypatch):
    ex = PaperExchange(cfg, D(10_000), NOW, POL)
    seen = []
    real = ex._entry_violations
    monkeypatch.setattr(ex, "_entry_violations", lambda *a, **k: seen.append(real(*a, **k)[1]) or real(*a, **k))
    ex.submit_entry(TradeProposal(**proposal_dict(proposed_position_size="0.010", proposed_take_profit="130000")),
                    _market("0.001", "0.1"), kind=OrderType.MARKET, now=NOW, marks={})
    ex.on_bar(_bar(0, "100000", "100500", "99500", "100200", v="0.04"))
    ex.on_bar(_bar(1, "100200", "100500", "99500", "100200", v="0.04"))
    buys = [f.fill_id for f in ex.fills if f.side is Side.BUY]
    assert list(ex._fill_budgets) == buys and list(ex._fill_budgets.values()) == seen
    assert seen[0] == D("50.0") and seen[1] != seen[0]  # each fill keeps the budget of ITS OWN snapshot


def test_a_refused_entry_leaves_no_budget_record(cfg):
    ex, order = _setup(cfg)
    order.kind, order.price = OrderType.MARKET, None
    ex.on_bar(_bar(0, "108000", "109000", "107000", "108500"))  # refused at the fill
    assert ex._fill_budgets == {} and ex.risk_events


def test_a_second_budget_for_the_same_fill_is_a_conflict(cfg):
    ex = PaperExchange(cfg, D(10_000), NOW, POL)
    ex._note_budget("f1", D("50"))
    ex._note_budget("f1", D("50"))  # identical: nothing happens
    with pytest.raises(ContractError):
        ex._note_budget("f1", D("49"))
    assert ex._fill_budgets == {"f1": D("50")}


def test_the_stop_risk_check_charges_only_the_fees_still_held(cfg):
    import tradeplat.paper.exchange as mod

    ex, order = _setup(cfg)
    bar = _bar(0, "100500", "101000", "99900", "100800")
    ex.positions["BTCUSDT"] = mod.Pos(D("0.001"), D("100.5"), D(0))
    assert "stop_risk_exceeds_budget" not in _candidate(ex, order, bar)
    ex.positions["BTCUSDT"] = mod.Pos(D("0.001"), D("100.5"), D(100))  # an absurd pool must show up in the check
    assert "stop_risk_exceeds_budget" in _candidate(ex, order, bar)


def test_failure_after_the_pool_changed_restores_it_in_place_and_the_retry_matches(cfg, monkeypatch):
    import tradeplat.paper.exchange as mod

    ex, order = _setup(cfg)
    ex.positions["BTCUSDT"] = pos = mod.Pos()
    real = mod.Fill
    monkeypatch.setattr(mod, "Fill", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("injected")))
    bar = _bar(0, "100500", "101000", "99900", "100800")
    with pytest.raises(RuntimeError):
        ex.on_bar(bar)  # fails after the ledger post and the position, pool update
    assert ex.positions["BTCUSDT"] is pos and (pos.qty, pos.cost, pos.entry_fees) == (0, 0, 0)
    assert ex._fill_budgets == {}
    monkeypatch.setattr(mod, "Fill", real)
    assert len(ex.on_bar(bar)) == 1
    assert ex.positions["BTCUSDT"] is pos and pos.entry_fees == ex.fills[0].fee and ex.reconcile() == []


def test_failure_after_the_budget_was_recorded_removes_exactly_that_key(cfg, monkeypatch):
    ex, order = _setup(cfg)
    real = ex._note_budget

    def note_then_fail(fill_id, budget):
        real(fill_id, budget)
        raise RuntimeError("injected")

    monkeypatch.setattr(ex, "_note_budget", note_then_fail)
    with pytest.raises(RuntimeError):
        ex.on_bar(_bar(0, "100500", "101000", "99900", "100800"))
    assert ex._fill_budgets == {} and not ex.fills and order.filled_qty == 0
    monkeypatch.setattr(ex, "_note_budget", real)
    ex.on_bar(_bar(0, "100500", "101000", "99900", "100800"))
    assert len(ex._fill_budgets) == 1 and ex.reconcile() == []


def test_accounting_rules_are_v2_and_the_fingerprint_changed():
    import hashlib

    from tradeplat.core.decimals import canonical_text
    from tradeplat.paper.numeric import RULES

    assert RULES == "round-against-trader/v2"
    parts = [canonical_text(x) for x in (POL.quote_quantum, POL.max_initial_cash, POL.max_notional, POL.max_balance)]
    v1 = hashlib.sha256("|".join(("round-against-trader/v1", *parts)).encode()).hexdigest()
    assert POL.fingerprint != v1
    assert POL.fingerprint == hashlib.sha256("|".join((RULES, *parts)).encode()).hexdigest()


def test_reconcile_catches_a_bad_pool_a_missing_budget_and_an_unknown_lifecycle(cfg):
    ex, _, order = _fee_scenario(cfg)
    assert ex.reconcile() == []
    ex.positions["BTCUSDT"].entry_fees = D("0.00000001")
    assert any("flat_fee_residue" in p or "positions: " in p for p in ex.reconcile())
    ex.positions["BTCUSDT"].entry_fees = D(0)
    first = next(iter(ex._fill_budgets))
    saved = ex._fill_budgets.pop(first)
    assert any("budget_missing" in p for p in ex.reconcile())
    ex._fill_budgets[first] = saved
    del ex._lifecycles[order.order_id]
    assert any("lifecycle_unknown" in p for p in ex.reconcile())


def _two_lifecycles(cfg):
    """A: partial entry, remainder cancelled, partial manual close, final close. B: new entry, still open."""
    ex = PaperExchange(cfg, D(10_000), NOW, POL)
    _, a = ex.submit_entry(TradeProposal(**proposal_dict(proposed_position_size="0.010",
                                                         proposed_take_profit="130000")),
                           _market("0.001", "0.1"), kind=OrderType.MARKET, now=NOW, marks={})
    ex.on_bar(_bar(0, "100000", "100500", "99500", "100200", v="0.04"))  # buys 0.004
    ex.cancel(a.order_id, action_id="a", at=NOW, actor="test")  # the remainder is dropped; exits now cover 0.004
    ex.close_position("BTCUSDT", NOW + H, action_id=str(NOW + H), actor="t")
    ex.on_bar(_bar(1, "100200", "100500", "99500", "100200", v="0.02"))  # sells 0.002
    ex.on_bar(_bar(2, "100200", "100500", "99500", "100200", v="5"))  # sells the other 0.002
    assert ex.positions["BTCUSDT"].qty == 0 and ex.positions["BTCUSDT"].entry_fees == 0
    snapshot_a = (ex._lifecycles[a.order_id], dict(ex._fill_budgets), len(ex.fills))
    _, b = ex.submit_entry(TradeProposal(**proposal_dict(trade_id="t-00000002", proposed_position_size="0.010",
                                                         proposed_take_profit="130000")),
                           _market("0.001", "0.1"), kind=OrderType.MARKET, now=NOW, marks={})
    ex.on_bar(_bar(3, "100000", "100500", "99500", "100200", v="0.04"))  # buys 0.004
    return ex, a, b, snapshot_a


def test_a_new_lifecycle_on_the_same_symbol_inherits_nothing(cfg):
    ex, a, b, (life_a, budgets_a, n_fills_a) = _two_lifecycles(cfg)
    assert a.order_id != b.order_id and set(ex._lifecycles) == {a.order_id, b.order_id}
    first_b = ex.fills[n_fills_a]
    assert first_b.order_id == b.order_id
    assert ex.positions["BTCUSDT"].entry_fees == first_b.fee  # only B's own fee: nothing carried over from A
    assert ex._lifecycles[a.order_id] == life_a  # A is exactly as approved
    assert {k: v for k, v in ex._fill_budgets.items() if k in budgets_a} == budgets_a
    assert set(ex._fill_budgets) - set(budgets_a) == {first_b.fill_id}  # B's budget is its own
    assert ex.reconcile() == []
    ex.on_bar(_bar(4, "100200", "100500", "99500", "100200", v="0.04"))  # B buys another 0.004
    assert ex.positions["BTCUSDT"].entry_fees == sum((f.fee for f in ex.fills if f.order_id == b.order_id), D(0))
    assert ex.reconcile() == []


def test_entry_fees_reconcile_across_completed_and_open_lifecycles(cfg):
    ex, a, b, _ = _two_lifecycles(cfg)
    ex.on_bar(_bar(4, "100200", "100500", "99500", "100200", v="0.04"))
    pool, shares, buy_fees, sell_fees = {}, D(0), D(0), D(0)  # a replay written separately from reconcile()
    held = {}
    for f in ex.fills:
        if f.side is Side.BUY:
            held[f.symbol] = held.get(f.symbol, D(0)) + f.qty
            pool[f.symbol] = pool.get(f.symbol, D(0)) + f.fee
            buy_fees += f.fee
        else:
            share, pool[f.symbol] = POL.split_entry_fee(pool[f.symbol], f.qty, held[f.symbol])
            held[f.symbol] -= f.qty
            shares += share
            sell_fees += f.fee
    assert buy_fees == shares + sum(pool.values(), D(0))  # every entry fee attributed exactly once, both lifecycles
    assert ex.ledger.balance(FEES) == buy_fees + sell_fees
    assert pool["BTCUSDT"] == ex.positions["BTCUSDT"].entry_fees
    ex.close_position("BTCUSDT", NOW + 5 * H, action_id=str(NOW + 5 * H), actor="t")
    ex.on_bar(_bar(5, "100200", "100500", "99500", "100200", v="50"))
    assert ex.positions["BTCUSDT"].qty == 0 and ex.positions["BTCUSDT"].entry_fees == 0  # flat: zero pool
    assert ex.reconcile() == []


def test_a_failed_bar_leaves_neither_a_fill_nor_a_budget_and_the_retry_leaves_exactly_one(cfg, monkeypatch):
    ex, order = _setup(cfg)
    real = ex._note_budget

    def note_then_fail(fill_id, budget):
        real(fill_id, budget)
        raise RuntimeError("injected")

    monkeypatch.setattr(ex, "_note_budget", note_then_fail)
    bar = _bar(0, "100500", "101000", "99900", "100800")
    with pytest.raises(RuntimeError):
        ex.on_bar(bar)
    assert not ex.fills and not ex._fill_budgets and len(ex.ledger.entries) == 1 and not ex.risk_events
    monkeypatch.setattr(ex, "_note_budget", real)
    ex.on_bar(bar)
    state = (list(ex.fills), dict(ex._fill_budgets), len(ex.ledger.entries), list(ex.risk_events))
    assert len(ex.fills) == 1 and list(ex._fill_budgets) == [ex.fills[0].fill_id]
    assert len(ex.ledger.entries) == 2 and ex.risk_events == []  # the deposit and one fill, nothing doubled
    assert ex.on_bar(bar) == []  # replaying the committed bar changes nothing
    assert state == (list(ex.fills), dict(ex._fill_budgets), len(ex.ledger.entries), list(ex.risk_events))
    assert ex.reconcile() == []


def _gap(cfg, open_price, budget=None, v="100"):
    """Entry fills in bar 0; bar 1 opens at open_price (a gap through the 99000 stop)."""
    from dataclasses import replace

    ex, order = _setup(cfg)
    if budget is not None:
        ex._lifecycles[order.order_id] = replace(ex._lifecycles[order.order_id], submission_budget=budget)
    ex.on_bar(_bar(0, "100500", "101000", "99900", "100800"))
    ex.on_bar(_bar(1, open_price, str(D(open_price) + 500), str(D(open_price) - 500), open_price, v=v))
    return ex, order


def _net_loss(ex, order):
    """Independent of the exchange: entry gross + fees minus exit gross + fees, straight from the fills."""
    buys = sum((POL.gross(f.side, f.qty, f.price) + f.fee for f in ex.fills if f.side is Side.BUY), D(0))
    sells = sum((POL.gross(f.side, f.qty, f.price) - f.fee for f in ex.fills if f.side is Side.SELL), D(0))
    return buys - sells


def test_stop_gap_event_carries_the_posted_net_loss_and_the_original_approval(cfg):
    ex, order = _gap(cfg, "90000")
    [ev] = ex.risk_events
    ev_ = dict(ev.evidence)
    # hand-computed: bought 0.010 at 100000 (gross 1000, fee 1); stop gaps to 90000, sold at 89955
    # (gross 899.55, fee 0.89955): 1000 + 1 - 899.55 + 0.89955 = 102.34955
    assert ev_["net_loss"] == "102.34955" and D(ev_["net_loss"]) == _net_loss(ex, order)
    assert ev_["submission_budget"] == "50" and ev_["submission_equity"] == "10000"
    assert ev_["final_stop_fill"] == ex.fills[-1].fill_id and ev_["entry_execution_budgets"] == "50"
    assert ev_["risk_config_sha256"] == ex._lifecycles[order.order_id].risk_config_sha256
    assert ev_["policy_fingerprint"] == POL.fingerprint and ev_["accounting_rules"] == "round-against-trader/v2"
    assert ev.trade_id == order.order_id and ev.bar_key == ex.fills[-1].fill_id.split(":", 2)[2]
    assert ex.positions["BTCUSDT"].qty == 0 and not ex.halted and not ex.reporting_failures


def test_the_original_budget_decides_not_the_cash_left_after_the_loss(cfg):
    ex, order = _gap(cfg, "95250")
    loss = _net_loss(ex, order)
    assert D("49.75") < loss < D(50)  # above the old test (0.5 percent of the cash left, ~49.75), below the approval
    assert ex.risk_events == [] and ex.reporting_failures == []


def test_equal_to_the_budget_is_within_it_and_one_quantum_more_is_not(cfg):
    ex, order = _gap(cfg, "90000")
    loss = _net_loss(ex, order)
    equal, _ = _gap(cfg, "90000", budget=loss)
    assert equal.risk_events == []
    over, _ = _gap(cfg, "90000", budget=loss - D("1e-8"))
    assert len(over.risk_events) == 1


def test_a_partial_stop_then_the_final_stop_gives_one_event_over_all_exits(cfg):
    ex, order = _setup(cfg)
    ex.on_bar(_bar(0, "100500", "101000", "99900", "100800"))
    ex.on_bar(_bar(1, "90000", "90500", "88000", "89000", v="0.03"))  # only part of the stop can fill
    assert ex.risk_events == []
    ex.on_bar(_bar(2, "89000", "89500", "88000", "88500"))
    [ev] = ex.risk_events
    sells = [f for f in ex.fills if f.side is Side.SELL]
    assert len(sells) == 2 and D(dict(ev.evidence)["net_loss"]) == _net_loss(ex, order)
    assert dict(ev.evidence)["final_stop_fill"] == sells[-1].fill_id


def test_a_take_profit_partial_then_a_stop_final_counts_every_exit(cfg):
    ex, order = _setup(cfg)
    ex.on_bar(_bar(0, "100500", "101000", "99900", "100800"))
    ex.on_bar(_bar(1, "103500", "104000", "103200", "103800", v="0.03"))  # take-profit 103000 fills in part
    assert ex.positions["BTCUSDT"].qty > 0
    ex.on_bar(_bar(2, "80000", "80500", "79000", "79500"))  # then a deep gap through the stop
    [ev] = ex.risk_events
    kinds = [ex.orders[f.order_id].kind for f in ex.fills if f.side is Side.SELL]
    assert kinds == [OrderType.TAKE_PROFIT, OrderType.STOP_LOSS]
    assert D(dict(ev.evidence)["net_loss"]) == _net_loss(ex, order)


def test_a_manual_close_with_a_big_loss_is_not_a_stop_gap_event(cfg):
    ex, order = _setup(cfg)
    ex.on_bar(_bar(0, "100500", "101000", "99900", "100800"))
    close = ex.close_position("BTCUSDT", NOW + H, action_id=str(NOW + H), actor="t")
    assert all(o.status.value == "CANCELED" for o in ex.orders.values() if o.parent_id == order.order_id)
    ex.on_bar(_bar(1, "90000", "90500", "88000", "89000"))  # the stop level was crossed, but the stop is gone
    assert [ex.orders[f.order_id].kind for f in ex.fills if f.side is Side.SELL] == [OrderType.MARKET]
    assert ex.fills[-1].order_id == close.order_id and ex.risk_events == [] and ex.positions["BTCUSDT"].qty == 0


def test_successive_lifecycles_on_one_symbol_report_separately(cfg):
    ex, a = _gap(cfg, "90000")
    _, b = ex.submit_entry(TradeProposal(**proposal_dict(trade_id="t-00000002")), _market("0.001", "0.1"),
                           kind=OrderType.LIMIT, now=NOW, marks={})
    ex.on_bar(_bar(2, "100500", "101000", "99900", "100800"))
    ex.on_bar(_bar(3, "90000", "90500", "88000", "89000"))
    first, second = ex.risk_events
    assert (first.trade_id, second.trade_id) == (a.order_id, b.order_id) and first.event_id != second.event_id
    e1, e2 = dict(first.evidence), dict(second.evidence)
    assert e1["final_stop_fill"] != e2["final_stop_fill"] and e1["submission_budget"] != e2["submission_budget"]
    assert ex.reconcile() == []


def test_replaying_the_bar_adds_no_event_and_a_conflicting_event_is_a_reporting_failure_only(cfg):
    from tradeplat.paper.events import RiskEvent
    from tradeplat.paper.events import record as record_event

    ex, order = _gap(cfg, "90000")
    n = len(ex.risk_events)
    ex.on_bar(_bar(1, "90000", "90500", "89500", "90000"))  # same bar key: a no-op
    assert len(ex.risk_events) == n
    # a different event already holds this lifecycle's id: reporting must not reverse the stop that follows
    ex2, order2 = _setup(cfg)
    ex2.on_bar(_bar(0, "100500", "101000", "99900", "100800"))
    record_event(ex2.risk_events, ex2._event_ids, RiskEvent(order2.order_id, NOW, ("other",), "execution", "k",
                                                            EventType.STOP_GAP_LOSS))
    ex2.on_bar(_bar(1, "90000", "90500", "88000", "89000"))
    assert ex2.positions["BTCUSDT"].qty == 0 and ex2.fills[-1].side is Side.SELL  # the exit stands
    [failure] = ex2.reporting_failures
    assert failure.kind == "diagnostic" and "ContractError" in failure.message and len(ex2.risk_events) == 1
    assert any("reporting: " in p for p in ex2.reconcile())  # never silent


def test_an_accounting_mismatch_is_not_hidden_and_blocks_new_entries_but_the_exit_stands(cfg):
    ex, order = _setup(cfg)
    ex.on_bar(_bar(0, "100500", "101000", "99900", "100800"))
    del ex.ledger._by_id[ex.fills[0].fill_id]  # the entry fill loses its ledger entry
    ex.on_bar(_bar(1, "90000", "90500", "88000", "89000"))
    assert ex.positions["BTCUSDT"].qty == 0 and ex.fills[-1].side is Side.SELL  # protective exit stands
    [failure] = ex.reporting_failures
    assert failure.kind == "accounting_integrity" and failure.message == "no_ledger_entry"  # a fixed code only
    assert ex.integrity_blocked and ex.entries_blocked and ex.risk_events == []  # no loss figure claimed
    assert any("reporting: " in p for p in ex.reconcile())


def test_exits_that_cannot_be_tied_to_the_entry_make_no_claim(cfg):
    ex, order = _setup(cfg)
    ex.on_bar(_bar(0, "100500", "101000", "99900", "100800"))
    ex.on_bar(_bar(1, "103500", "104000", "103200", "103800", v="0.03"))  # take-profit sells part
    tp = next(o for o in ex.orders.values() if o.kind is OrderType.TAKE_PROFIT)
    tp.parent_id = None  # that exit can no longer be tied to its entry
    ex.on_bar(_bar(2, "80000", "80500", "79000", "79500"))  # the stop flattens the rest
    assert ex.positions["BTCUSDT"].qty == 0 and ex.risk_events == []  # no figure claimed from a partial picture
    assert [f.kind for f in ex.reporting_failures] == ["accounting_integrity"]
    assert ex.reporting_failures[0].message == "exit_quantity_mismatch"


def test_a_reporting_failure_is_rolled_back_with_its_bar(cfg, monkeypatch):
    ex, _ = _setup(cfg)
    ex.on_bar(_bar(0, "100500", "101000", "99900", "100800"))
    del ex.ledger._by_id[ex.fills[0].fill_id]
    real = ex._record_stop_gap_loss

    def record_then_fail(*a, **k):
        real(*a, **k)
        raise RuntimeError("injected")

    monkeypatch.setattr(ex, "_record_stop_gap_loss", record_then_fail)
    with pytest.raises(RuntimeError):
        ex.on_bar(_bar(1, "90000", "90500", "88000", "89000"))
    assert ex.reporting_failures == [] and ex.positions["BTCUSDT"].qty > 0  # bar undone, so is its report
    assert not ex.integrity_blocked and not ex.halted  # and no block is left behind without its reason
    ex.resume()  # nothing to refuse


def test_a_failure_after_the_event_was_recorded_rolls_the_whole_bar_back_and_the_retry_records_once(cfg, monkeypatch):
    ex, order = _setup(cfg)
    ex.on_bar(_bar(0, "100500", "101000", "99900", "100800"))
    real = ex._record_stop_gap_loss

    def record_then_fail(*a, **k):
        real(*a, **k)
        raise RuntimeError("injected")

    monkeypatch.setattr(ex, "_record_stop_gap_loss", record_then_fail)
    bar = _bar(1, "90000", "90500", "88000", "89000")
    with pytest.raises(RuntimeError):
        ex.on_bar(bar)
    assert ex.risk_events == [] and ex._event_ids == {} and ex.positions["BTCUSDT"].qty > 0
    monkeypatch.setattr(ex, "_record_stop_gap_loss", real)
    ex.on_bar(bar)
    assert len(ex.risk_events) == 1 and ex.positions["BTCUSDT"].qty == 0 and ex.reconcile() == []


def test_the_evidence_is_the_same_under_another_decimal_context(cfg):
    from decimal import ROUND_DOWN, localcontext

    ex, order = _gap(cfg, "90000")
    bar = _bar(1, "90000", "90500", "89500", "90000")
    with localcontext() as c:  # the loss sums use exact fractions, so a coarse ambient context cannot change them
        c.prec, c.rounding = 3, ROUND_DOWN
        again = ex._stop_gap_event(order.order_id, bar, ex.fills[-1])
    assert again is not None and again.evidence == ex.risk_events[0].evidence


def _blocked(cfg):
    """An exchange whose stop bar produced an accounting-integrity failure (an entry fill lost its ledger entry)."""
    ex, order = _setup(cfg)
    ex.on_bar(_bar(0, "100500", "101000", "99900", "100800"))
    del ex.ledger._by_id[ex.fills[0].fill_id]
    ex.on_bar(_bar(1, "90000", "90500", "88000", "89000"))
    assert ex.integrity_blocked
    return ex, order


def test_resume_cannot_clear_an_integrity_block_but_an_ordinary_halt_resumes(cfg):
    from tradeplat.paper.exchange import AccountingIntegrityError

    ex, _ = _setup(cfg)
    ex.halt(now=NOW)
    ex.resume()
    assert not ex.halted  # an ordinary halt resumes as before
    blocked, _ = _blocked(cfg)
    blocked.halt(now=NOW)
    with pytest.raises(AccountingIntegrityError):
        blocked.resume()
    assert blocked.halted and blocked.integrity_blocked
    for i in range(2, 6):  # nothing clears it by itself
        blocked.on_bar(_bar(i, "100000", "100500", "99500", "100000"))
    assert blocked.integrity_blocked and any("reporting: " in p for p in blocked.reconcile())


def test_an_integrity_block_refuses_new_entries_but_not_protective_exits(cfg):
    ex, order = _setup(cfg)
    ex.on_bar(_bar(0, "100500", "101000", "99900", "100800"))
    from tradeplat.paper.exchange import ReportingFailure

    ex.reporting_failures.append(ReportingFailure("accounting_integrity", order.order_id, "k", "ledger_cash_mismatch"))
    ex.on_bar(_bar(1, "90000", "90500", "88000", "89000"))  # the stop still fills while blocked
    assert ex.positions["BTCUSDT"].qty == 0 and ex.fills[-1].side is Side.SELL
    decision, new = ex.submit_entry(TradeProposal(**proposal_dict(trade_id="t-00000002")), _market("0.001", "0.1"),
                                    kind=OrderType.LIMIT, now=NOW, marks={})
    assert new is None and "kill_switch_engaged" in decision.violations  # no new exposure


def test_a_block_with_a_pending_entry_cancels_it(cfg):
    ex, order = _setup(cfg)
    from tradeplat.paper.exchange import ReportingFailure

    ex.reporting_failures.append(ReportingFailure("accounting_integrity", order.order_id, "k", "no_ledger_entry"))
    ex.on_bar(_bar(0, "100500", "101000", "99900", "100800"))  # the entry would have filled
    assert not ex.fills and order.status.value == "CANCELED"


def test_an_integrity_failure_cancels_pending_entries_of_other_symbols_at_once(cfg):
    ex, _ = _setup(cfg)
    eth = MarketSnapshot(symbol="ETHUSDT", bid=D("2999.9"), ask=D("3000.0"), quote_volume_24h=D("1e10"),
                         rules=SymbolRules(tick_size=D("0.1"), step_size=D("0.001"), min_qty=D("0.001"),
                                           max_qty=D(1000), min_notional=D(10)))
    _, pending = ex.submit_entry(
        TradeProposal(**proposal_dict(trade_id="t-00000002", symbol="ETHUSDT", proposed_entry="3000",
                                      proposed_stop_loss="2970", proposed_take_profit="3090",
                                      proposed_position_size="0.3")),
        eth, kind=OrderType.LIMIT, now=NOW, marks={})
    assert pending is not None and pending.status.value == "OPEN"
    ex.on_bar(_bar(0, "100500", "101000", "99900", "100800"))
    del ex.ledger._by_id[ex.fills[0].fill_id]
    ex.on_bar(_bar(1, "90000", "90500", "88000", "89000"))  # integrity failure on the BTC stop
    assert ex.integrity_blocked and pending.status.value == "CANCELED"  # no waiting for ETH's next bar


def test_a_numeric_failure_after_an_integrity_report_keeps_only_the_ordinary_halt(cfg, monkeypatch):
    ex, order = _setup(cfg)
    ex.on_bar(_bar(0, "100500", "101000", "99900", "100800"))
    del ex.ledger._by_id[ex.fills[0].fill_id]
    real = ex._record_stop_gap_loss

    def report_then_numeric_failure(*a, **k):
        real(*a, **k)
        raise NumericError("injected")

    monkeypatch.setattr(ex, "_record_stop_gap_loss", report_then_numeric_failure)
    with pytest.raises(NumericError):
        ex.on_bar(_bar(1, "90000", "90500", "88000", "89000"))
    assert ex.reporting_failures == [] and not ex.integrity_blocked  # the report went with its bar
    assert ex.halted and ex.positions["BTCUSDT"].qty > 0  # the numeric halt stays, the exit was undone
    ex.resume()  # an ordinary halt with a known reason, resumable


def test_a_repeated_bar_adds_no_second_failure(cfg):
    ex, _ = _blocked(cfg)
    n = len(ex.reporting_failures)
    ex.on_bar(_bar(1, "90000", "90500", "88000", "89000"))  # the committed bar again
    assert len(ex.reporting_failures) == n == 1


def test_a_failure_message_is_a_code_or_a_class_name_never_raw_text(cfg, monkeypatch):
    import tradeplat.paper.exchange as mod

    ex, _ = _setup(cfg)
    ex.on_bar(_bar(0, "100500", "101000", "99900", "100800"))
    monkeypatch.setattr(mod, "record", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("secret-token /home/x")))
    ex.on_bar(_bar(1, "90000", "90500", "88000", "89000"))
    [failure] = ex.reporting_failures
    assert failure.kind == "diagnostic" and failure.message == "RuntimeError"
    assert ex.positions["BTCUSDT"].qty == 0  # and the exit stands
    assert not ex.integrity_blocked and not ex.entries_blocked  # a failed report alone blocks nothing


def test_process_control_exceptions_are_not_turned_into_reports(cfg, monkeypatch):
    ex, _ = _setup(cfg)
    ex.on_bar(_bar(0, "100500", "101000", "99900", "100800"))
    monkeypatch.setattr(ex, "_stop_gap_event", lambda *a, **k: (_ for _ in ()).throw(KeyboardInterrupt()))
    with pytest.raises(KeyboardInterrupt):
        ex.on_bar(_bar(1, "90000", "90500", "88000", "89000"))
    assert ex.reporting_failures == [] and ex.positions["BTCUSDT"].qty > 0  # the whole bar was undone


def _partial_then_gap(cfg, size, open1, vol0="0.1"):
    ex = PaperExchange(cfg, D(10_000), NOW, POL)
    proposal = TradeProposal(**proposal_dict(proposed_position_size=size, proposed_take_profit="130000"))
    _, order = ex.submit_entry(proposal, _market("0.001", "0.1"),
                               kind=OrderType.MARKET, now=NOW, marks={})
    ex.on_bar(_bar(0, "100000", "100500", "99500", "100200", v=vol0))  # small volume: a partial fill at 100000
    held = ex.positions["BTCUSDT"].qty
    assert 0 < held < order.qty
    ex.on_bar(_bar(1, open1, str(D(open1) + 500), str(D(open1) - 500), open1, v="100"))
    return ex, order, held


def test_continuation_fill_is_judged_on_the_combined_position_exposure(cfg):
    ex, order, held = _partial_then_gap(cfg, "0.019", "106000")  # remainder alone is 9.5% of equity, combined 20.1%
    assert order.status.value == "CANCELED" and ex.positions["BTCUSDT"].qty == held  # earlier fill kept, rest dropped
    assert "position_notional_too_large" in ex.risk_events[-1].violations
    assert any(o.kind is OrderType.STOP_LOSS and o.status.value == "OPEN" for o in ex.orders.values())  # protected


def test_continuation_fill_is_judged_on_the_combined_stop_risk(cfg):
    ex, order, held = _partial_then_gap(cfg, "0.010", "108000", "0.05")  # remainder alone loses ~46, under 50
    assert order.status.value == "CANCELED" and ex.positions["BTCUSDT"].qty == held
    assert ex.risk_events[-1].violations == ("stop_risk_exceeds_budget",)


def test_stop_gap_loss_beyond_budget_is_recorded_but_the_exit_still_fills_and_nothing_halts(cfg):
    ex, _ = _setup(cfg)
    ex.on_bar(_bar(0, "100500", "101000", "99900", "100800"))
    ex.on_bar(_bar(1, "90000", "90500", "88000", "89000"))  # gaps far through the 99000 stop: loses ~100 vs budget ~50
    assert ex.positions["BTCUSDT"].qty == 0 and not ex.halted
    assert [e.violations for e in ex.risk_events] == [("stop_gap_loss_exceeds_budget",)]
    assert ex.risk_events[0].stage == "execution"


def test_a_stop_that_fills_within_budget_records_nothing(cfg):
    ex, _ = _setup(cfg)
    ex.on_bar(_bar(0, "100500", "101000", "99900", "100800"))
    ex.on_bar(_bar(1, "100000", "100100", "98900", "99000"))  # touches the stop: loss ~13, budget ~50
    assert ex.positions["BTCUSDT"].qty == 0 and ex.risk_events == []


def test_cancelled_remainder_resizes_protective_exits_to_the_held_quantity(cfg):
    ex, order = _setup(cfg)
    ex.on_bar(_bar(0, "100500", "101000", "99900", "100800", v="0.03"))
    held = ex.positions["BTCUSDT"].qty
    assert 0 < held < order.qty and all(o.qty == order.qty for o in ex.orders.values())
    ex.halt(now=NOW)
    exits = [o for o in ex.orders.values() if o.side is Side.SELL]
    assert exits and all(o.qty == held and o.status.value == "OPEN" for o in exits)


def test_stop_gap_loss_is_recorded_once_when_the_trade_is_finally_closed(cfg):
    ex, _ = _setup(cfg)
    ex.on_bar(_bar(0, "100500", "101000", "99900", "100800"))
    ex.on_bar(_bar(1, "90000", "90500", "88000", "89000", v="0.03"))  # volume cap: only part of the stop can fill
    assert 0 < ex.positions["BTCUSDT"].qty and ex.risk_events == []  # still open: judged only when it is closed
    ex.on_bar(_bar(2, "89000", "89500", "88000", "88500"))
    assert ex.positions["BTCUSDT"].qty == 0 and len(ex.risk_events) == 1


def _candidate(ex, order, bar):
    from tradeplat.paper.exchange import Pos

    ex.positions.setdefault(order.symbol, Pos())  # the bar loop does this before the check
    price = D("100500")
    return ex._entry_violations(order, order.qty, price, bar)[0]  # noqa: SLF001 - the violations only


def test_entry_is_refused_when_another_held_symbol_has_no_mark(cfg):
    import tradeplat.paper.exchange as mod

    ex, order = _setup(cfg)
    ex.positions["ETHUSDT"] = mod.Pos(D(1), D(3000))  # held, but no closed bar has ever priced it
    assert "missing_mark:ETHUSDT" in _candidate(ex, order, _bar(0, "100500", "101000", "99900", "100800"))
    ex._marks["ETHUSDT"] = D(3000)  # noqa: SLF001
    assert "missing_mark:ETHUSDT" not in _candidate(ex, order, _bar(0, "100500", "101000", "99900", "100800"))


def test_cash_check_excludes_only_the_orders_own_reservation(cfg):
    import tradeplat.paper.exchange as mod

    ex, order = _setup(cfg)  # entry reserves ~1001 of 10000
    bar = _bar(0, "100500", "101000", "99900", "100800")
    other = mod.Order("o2", "ETHUSDT", Side.BUY, OrderType.LIMIT, D(1), D(3000), D("0.001"), D("0.1"), NOW, NOW,
                      reserved_cash=D(8700))
    ex.orders["o2"] = other  # someone else holds 8700: free = 10000 - 8700 = 1300 >= cost 1005
    assert "insufficient_cash" not in _candidate(ex, order, bar)  # counting its own reservation too would refuse
    other.reserved_cash = D(9200)  # free = 800 < cost
    assert "insufficient_cash" in _candidate(ex, order, bar)
