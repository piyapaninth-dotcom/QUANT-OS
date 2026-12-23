"""M6-S3-H runner hardening. FIXTURES ARE HAND-WRITTEN AND SYNTHETIC: not market data, no performance meaning."""
import decimal
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal as D
from fractions import Fraction as F

import pytest

import tradeplat.paper.exchange as mod
from tests.conftest import proposal_dict
from tests.test_backtest_dataset import T0, H, build
from tests.test_backtest_runner import BARS, market, px
from tests.test_paper_numeric import POL
from tests.test_paper_regression import _state
from tradeplat.backtest.runner import Intent, run_backtest
from tradeplat.core.schemas import TradeProposal
from tradeplat.paper.exchange import PaperExchange
from tradeplat.paper.fills import OrderType, Side
from tradeplat.paper.ledger import FEES, REALIZED


def entry(now, symbol="BTCUSDT", trade_id="t-00000001", **over):
    ts = {"price": now - timedelta(seconds=5), "orderbook": now - timedelta(seconds=10)}
    mk = market().model_copy(update={"symbol": symbol})
    return Intent(TradeProposal(**proposal_dict(data_timestamps=ts, symbol=symbol, trade_id=trade_id, **over)), mk,
                  over.pop("kind", OrderType.MARKET))


def first_view(intents, margin=timedelta(0), kind=OrderType.MARKET):
    def decide(view):
        if view.batches_seen != 1:
            return []
        return [Intent(i.proposal, i.market, kind) for i in intents(view.now + margin)]
    return decide


def fresh(cfg):
    return PaperExchange(cfg, D(10_000), T0, POL)


def buys(ex):
    return [f for f in ex.fills if f.side is Side.BUY]


LONG = [px(i, "100000", "100500", "99900", "100100") for i in range(8)]  # never touches the 99000 stop


# ---------------- settle margin ----------------------------------------------------------------------------------
@pytest.mark.parametrize("kind", [OrderType.MARKET, OrderType.LIMIT])
@pytest.mark.parametrize("margin,first_bar_close", [
    (timedelta(0), 2),                      # decided at 1h close; the bar opening at 1h is the first eligible
    (timedelta(minutes=30), 3),             # the 1h bar opens before availability: skipped
    (timedelta(hours=1) - timedelta(seconds=1), 3),
    (timedelta(hours=1), 3),                # availability == a bar's open: that bar IS eligible (boundary inclusive)
    (timedelta(hours=1, seconds=1), 4),
    (timedelta(hours=2), 4),
])
def test_an_entry_never_trades_on_a_bar_opening_before_availability(cfg, margin, first_bar_close, kind):
    ex = fresh(cfg)
    r = run_backtest(build(LONG), ex, first_view(lambda t: [entry(t)], margin, kind), settle_margin=margin)
    [b] = buys(ex)
    assert b.at == T0 + first_bar_close * H and r.approved == 1 and r.settle_margin == margin
    assert b.at - H >= T0 + H + margin  # the bar's open is at or after close + margin


def test_a_margin_beyond_the_data_age_limit_is_rejected_as_stale(cfg):
    ex = fresh(cfg)
    margin = timedelta(seconds=120)  # price may be at most 60 s old; the proposal is stamped at the close
    dec = first_view(lambda t: [entry(t - margin)], margin)
    r = run_backtest(build(LONG), ex, dec, settle_margin=margin)
    assert r.rejected == 1 and r.approved == 0 and not ex.fills


@pytest.mark.parametrize("bad", [timedelta(seconds=-1), 0, 3600, None])
def test_a_bad_settle_margin_is_refused_before_anything_runs(cfg, bad):
    ex = fresh(cfg)
    with pytest.raises(ValueError):
        run_backtest(build(LONG), ex, lambda v: [], settle_margin=bad)  # type: ignore[arg-type]
    assert not ex.fills and len(ex.ledger.entries) == 1


# ---------------- multi-symbol barrier ----------------------------------------------------------------------------
def two(order=1):
    bars = [px(i, "100000", "100500", "99900", "100100") for i in range(4)]
    return (bars + [replace(b, symbol="ETHUSDT") for b in bars])[::order]


def two_decider(trace=None, ex=None):
    def decide(view):
        if trace is not None:
            trace.append((view.batches_seen, sorted(b.symbol for b in view.last_batch),
                          sorted(f.symbol for f in ex.fills if f.side is Side.BUY)))
        if view.batches_seen == 1:
            return [entry(view.now, "BTCUSDT", "t-00000001"), entry(view.now, "ETHUSDT", "t-00000002")]
        return []
    return decide


def test_every_fill_of_a_timestamp_is_applied_before_the_strategy_sees_the_batch(cfg):
    ex, trace = fresh(cfg), []
    run_backtest(build(two()), ex, two_decider(trace, ex))
    assert trace[0] == (1, ["BTCUSDT", "ETHUSDT"], [])  # nothing can have filled yet
    assert trace[1] == (2, ["BTCUSDT", "ETHUSDT"], ["BTCUSDT", "ETHUSDT"])  # both fills, then the decision


def test_input_symbol_order_cannot_change_decisions_or_results(cfg):
    out = []
    for order in (1, -1):
        ex, trace = fresh(cfg), []
        r = run_backtest(build(two(order)), ex, two_decider(trace, ex))
        out.append((r, trace, list(ex.fills), list(ex.ledger.entries)))
    assert out[0] == out[1]


# ---------------- reconciliation and completeness ----------------------------------------------------------------
def test_a_clean_run_is_verified(cfg):
    r = run_backtest(build(BARS), fresh(cfg), first_view(lambda t: [entry(t)]))
    assert r.verified and r.status == "verified" and r.reconcile_issues == ()


def test_real_accounting_damage_is_kept_visible_and_the_run_is_not_verified(cfg):
    ex = fresh(cfg)

    def damage(view):
        if view.batches_seen == 3:
            ex.positions["BTCUSDT"].qty += D(1)  # a position the ledger knows nothing about
        return [entry(view.now)] if view.batches_seen == 1 else []
    r = run_backtest(build(LONG), ex, damage)
    assert r.reconcile_issues and r.reconcile_issues == tuple(ex.reconcile())  # nothing dropped or repaired
    assert not r.reconciled and not r.verified and r.status == "failed_reconcile"


def test_a_gapped_research_run_is_incomplete_not_verified(cfg):
    gapped = [px(0, "100000", "100500", "99900", "100100"), px(3, "100000", "100500", "99900", "100100")]
    ex = fresh(cfg)
    r = run_backtest(build(gapped, allow_gaps=True), ex, lambda v: [], research_gaps=True)
    assert r.reconciled and not r.complete and r.status == "incomplete" and not r.verified


def test_an_integrity_block_is_not_verified(cfg, monkeypatch):
    ex = fresh(cfg)
    monkeypatch.setattr(PaperExchange, "integrity_blocked", property(lambda self: True))
    r = run_backtest(build(LONG), ex, lambda v: [])
    assert r.integrity_blocked and r.status == "failed_integrity" and not r.verified


# ---------------- Decimal determinism ----------------------------------------------------------------------------
ROUNDINGS = [decimal.ROUND_UP, decimal.ROUND_DOWN, decimal.ROUND_CEILING, decimal.ROUND_FLOOR,
             decimal.ROUND_HALF_UP, decimal.ROUND_HALF_DOWN, decimal.ROUND_HALF_EVEN, decimal.ROUND_05UP]
TRAPS = [decimal.InvalidOperation, decimal.DivisionByZero, decimal.Overflow, decimal.Inexact, decimal.Rounded,
         decimal.Subnormal, decimal.Underflow, decimal.FloatOperation]


def fingerprint(cfg, bars=BARS):
    ex = fresh(cfg)
    r = run_backtest(build(bars), ex, first_view(lambda t: [entry(t)]))
    return (r, list(ex.fills), list(ex.ledger.entries), {k: dict(vars(o)) for k, o in ex.orders.items()},
            list(ex.order_events.events), list(ex.risk_events))


def ctx_state(c):
    return (c.prec, c.rounding, c.Emin, c.Emax, c.capitals, c.clamp, dict(c.traps), dict(c.flags))


@pytest.mark.parametrize("prec", [1, 3, 28, 80])
@pytest.mark.parametrize("traps", [[], TRAPS])
def test_results_do_not_depend_on_the_ambient_decimal_context(cfg, prec, traps):
    base = fingerprint(cfg)
    for rounding in ROUNDINGS:
        with decimal.localcontext() as c:
            c.prec, c.rounding = prec, rounding
            c.clear_flags()
            for t in decimal.getcontext().traps:
                c.traps[t] = False
            for t in traps:
                c.traps[t] = True
            before = ctx_state(c)
            assert fingerprint(cfg) == base
            assert ctx_state(decimal.getcontext()) == before  # not changed, trapped or flagged


# ---------------- failure injection ------------------------------------------------------------------------------
def test_a_failure_while_processing_a_bar_rolls_that_bar_back_and_publishes_no_result(cfg, monkeypatch):
    ex, saved = fresh(cfg), []

    def decide(view):
        if view.batches_seen == 2:
            saved.append(_state(ex))  # after the entry filled, before the stop bar
        return [entry(view.now)] if view.batches_seen == 1 else []
    real, calls = mod.Fill, []

    def boom(*a, **k):
        calls.append(1)
        if len(calls) == 2:  # the stop-loss fill
            raise RuntimeError("injected")
        return real(*a, **k)
    monkeypatch.setattr(mod, "Fill", boom)
    with pytest.raises(RuntimeError, match="injected"):
        run_backtest(build(BARS), ex, decide)
    assert _state(ex) == saved[0] and len(buys(ex)) == 1 and ex.reconcile() == []


def test_a_strategy_failure_leaves_a_consistent_exchange_and_a_resume_never_duplicates(cfg):
    clean = fresh(cfg)
    run_backtest(build(BARS), clean, first_view(lambda t: [entry(t)]))
    ex = fresh(cfg)

    def bad(view):
        if view.batches_seen == 3:
            raise RuntimeError("strategy failed")
        return [entry(view.now)] if view.batches_seen == 1 else []
    with pytest.raises(RuntimeError, match="strategy failed"):
        run_backtest(build(BARS), ex, bad)
    assert ex.reconcile() == [] and len(buys(ex)) == 1
    r = run_backtest(build(BARS), ex, first_view(lambda t: [entry(t)]))  # replay the same bars on the same exchange
    assert list(ex.fills) == list(clean.fills) and list(ex.ledger.entries) == list(clean.ledger.entries)
    assert r.reconciled


def test_a_failed_submission_commits_nothing(cfg, monkeypatch):
    ex = fresh(cfg)

    def boom(*a, **k):
        raise RuntimeError("injected")
    monkeypatch.setattr(ex, "_commit_submission", boom)
    before = _state(ex)
    with pytest.raises(RuntimeError, match="injected"):
        run_backtest(build(BARS), ex, first_view(lambda t: [entry(t)]))
    assert not ex.orders and not ex.fills and ex.reconcile() == []
    assert [e for e in ex.ledger.entries] == before[0]


def test_a_failure_while_building_the_result_returns_no_result(cfg, monkeypatch):
    ex = fresh(cfg)

    def boom():
        raise RuntimeError("injected")
    monkeypatch.setattr(ex, "reconcile", boom)
    with pytest.raises(RuntimeError, match="injected"):
        run_backtest(build(BARS), ex, lambda v: [])


# ---------------- independent accounting -------------------------------------------------------------------------
def test_cash_fees_and_gross_realized_pnl_match_an_independent_fraction_calculation(cfg):
    ex = fresh(cfg)
    r = run_backtest(build(BARS), ex, first_view(lambda t: [entry(t)]))
    b, s = [f for f in ex.fills if f.side is Side.BUY], [f for f in ex.fills if f.side is Side.SELL]
    assert len(b) == 1 and len(s) == 1 and b[0].qty == s[0].qty  # one entry, fully closed by the stop
    notional = lambda f: F(f.qty) * F(f.price)  # noqa: E731
    fees = sum((F(f.fee) for f in ex.fills), F(0))
    gross = notional(s[0]) - notional(b[0])
    cash = F(10_000) - notional(b[0]) - F(b[0].fee) + notional(s[0]) - F(s[0].fee)
    assert gross < 0 and fees > 0
    for f in ex.fills:  # the fee is the configured rate x notional (to the 1e-8 quantum), nothing hidden
        assert abs(F(f.fee) - notional(f) * F(cfg.taker_fee_rate)) <= F(1, 10**8)
    assert F(ex.cash) == cash and F(ex.ledger.balance(FEES)) == fees
    assert -F(ex.ledger.balance(REALIZED)) == gross == sum((F(x) for x in r.gross_realized_by_bar), F(0))
    # Valid ONLY because the position is fully closed here (flat). With an open position, equity would also include
    # unrealized P&L.
    assert F(r.equity[-1]) == F(10_000) + gross - fees  # NET equity = start + GROSS realized - fees
    assert F(r.equity[-1] - r.equity[0]) != sum((F(x) for x in r.gross_realized_by_bar), F(0))  # net != gross
