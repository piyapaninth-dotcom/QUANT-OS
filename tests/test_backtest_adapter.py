"""M6-S4-B adapter tests. FIXTURES ARE HAND-WRITTEN AND SYNTHETIC: not market data, no performance meaning.

The price path is the zig-zag uptrend of the M4 trend tests (flat bars, so pivots are clean) for 8 bars, where the
trend-following baseline first signals (entry zone ~109.34 high, stop ~103.58, target ~119.85), followed by hand-written
bars that decide whether the LIMIT entry fills and whether the stop is hit.
"""
import copy
import decimal
from datetime import timedelta
from decimal import Decimal as D
from fractions import Fraction as F

import pytest

from tests.test_backtest_dataset import T0, H, bar, build
from tests.test_paper_numeric import POL
from tests.test_strategies_trend import S, zigzag
from tests.test_strategies_trend import cfg as tcfg
from tradeplat.backtest.adapter import (
    AdapterError,
    BacktestMarket,
    Diag,
    make_decider,
    signal_to_intent,
    view_to_context,
)
from tradeplat.backtest.clock import HistoricalClock
from tradeplat.backtest.feed import HistoricalFeed
from tradeplat.backtest.runner import run_backtest
from tradeplat.core.schemas import PortfolioSnapshot, SymbolRules
from tradeplat.paper.exchange import PaperExchange
from tradeplat.paper.fills import OrderType, Side
from tradeplat.strategies.breakout import BreakoutConfig
from tradeplat.strategies.contract import Signal
from tradeplat.trading.sizing import loss_per_unit

CLOSES = zigzag(8)  # the first signal appears on the 8th published bar


def flat(i, c, v=1_000_000):
    c = D(str(c))
    return bar(i, open=c, high=c, low=c, close=c, volume=D(v))


def ohlc(i, o, h, lo, c, v=1_000_000):
    return bar(i, open=D(o), high=D(h), low=D(lo), close=D(c), volume=D(v))


def lead():
    return [flat(i, c) for i, c in enumerate(CLOSES)]


def path(tail):
    return lead() + [ohlc(8 + k, *t) for k, t in enumerate(tail)]


# bar 8 opens at the close, dips under the limit and fills it; bar 9 crashes through the stop
FILL_THEN_STOP = [("109.0", "110", "108.5", "109.5"), ("109.5", "109.6", "100", "101"), ("101", "101", "100", "100"),
                  ("100", "100", "99", "99")]
# bar 8 stays above the limit: the order rests
NO_FILL = [("112", "113", "111", "112"), ("112", "113", "111", "112"), ("112", "113", "111", "112")]


def rules(**over):
    d = dict(tick_size=D("0.01"), step_size=D("0.001"), min_qty=D("0.001"), max_qty=D(1000), min_notional=D(10))
    d.update(over)
    return SymbolRules(**d)


def mkt(**over):
    return BacktestMarket("BTCUSDT", rules(**over), D(1))


def fresh(cfg):
    return PaperExchange(cfg, D(10_000), T0, POL)


CONFIG = tcfg(rsi_upper=95.0)


def go(cfg, bars, *, market=None, config=CONFIG, margin=timedelta(0), ex=None):
    ex = ex or fresh(cfg)
    dec = make_decider(S, config, market or mkt(), ex, cfg, settle_margin=margin)
    r = run_backtest(build(bars), ex, dec, settle_margin=margin)
    return ex, dec, r


def views(bars, upto=None):
    feed, out = HistoricalFeed(build(bars), HistoricalClock(T0)), []
    while (v := feed.advance()) is not None and (upto is None or len(out) < upto):
        out.append(v)
    return out


def signal_at(n=8, config=CONFIG):
    v = views(path(FILL_THEN_STOP))[n - 1]
    s = S.evaluate(view_to_context(v, "BTCUSDT", config), config)
    assert isinstance(s, Signal)
    return v, s


def portfolio(equity=10_000):
    return PortfolioSnapshot(equity=D(equity), available_cash=D(equity), peak_equity=D(equity),
                             realized_pnl_today=D(0), realized_pnl_week=D(0))


def codes(dec):
    return [d.code for d in dec.diagnostics]


# ---------------- end to end ---------------------------------------------------------------------------------------
def test_no_signal_means_no_orders_and_a_clean_verified_run(cfg):
    ex, dec, r = go(cfg, [flat(i, "100") for i in range(30)])
    assert set(codes(dec)) <= {Diag.NO_SIGNAL, Diag.CONTEXT_UNAVAILABLE} and Diag.NO_SIGNAL in codes(dec)
    assert not ex.orders and not dec.records and r.approved == r.rejected == 0 and r.verified


def test_a_valid_signal_becomes_one_accepted_limit_entry_that_fills_after_the_decision(cfg):
    ex, dec, r = go(cfg, path(FILL_THEN_STOP))
    [rec] = dec.records
    assert r.approved == 1 and r.rejected == 0 and r.verified and ex.reconcile() == []
    entry = ex.orders[f"{rec.trade_id}:entry"]
    assert entry.kind is OrderType.LIMIT and entry.price == D("109.33")  # zone high 109.3389.. floored to the tick
    [buy] = [f for f in ex.fills if f.side is Side.BUY]
    assert buy.at == T0 + 9 * H and rec.at == T0 + 8 * H  # decided at bar 7's close, filled on bar 8: not the same bar
    [sell] = [f for f in ex.fills if f.side is Side.SELL]
    assert sell.price < buy.price and sell.at == T0 + 10 * H and r.equity[-1] < r.equity[0]  # stopped out, costs paid


def test_the_intent_carries_provenance_levels_size_and_expiry(cfg):
    v, s = signal_at()
    out = signal_to_intent(s, v, portfolio(), mkt(), cfg)
    assert not isinstance(out, Diag)
    p = out.proposal
    assert (p.proposed_entry, p.proposed_stop_loss, p.proposed_take_profit) == (D("109.33"), D("103.57"), D("119.84"))
    assert out.kind is OrderType.LIMIT and out.expires_at is not None
    assert int(out.expires_at.timestamp() * 1000) == s.expires_at_ms
    assert p.data_timestamps == {"price": v.now} and p.confidence_score == s.confidence_score
    assert p.agent_reports == [f"signal:{s.signal_id}", f"signal_content:{s.content_fingerprint}"]
    assert len(p.supporting_evidence) == len(s.indicator_evidence) + len(s.structure_evidence) >= 1
    assert all(e.source_id.count(":") >= 6 and e.observed_at <= v.now for e in p.supporting_evidence)
    assert p.trade_id == signal_to_intent(s, v, portfolio(), mkt(), cfg).proposal.trade_id  # deterministic
    # size: the exact risk budget (0.5 % of 10 000) over the loss per unit, floored to the step; fees are visible
    per = loss_per_unit(p.proposed_entry, p.proposed_stop_loss, cfg.taker_fee_rate, cfg.slippage_bps)
    steps = int(F(50) / F(per) / F("0.001"))  # exact Fractions: the ambient Decimal context is never used
    assert F(p.proposed_position_size) == steps * F("0.001") and p.estimated_fees > 0
    assert p.estimated_risk <= D(50)


def test_a_close_stop_is_sized_to_the_position_limit_and_accepted(cfg):
    v, s = signal_at()
    out = signal_to_intent(tampered(s, stop_loss=D("109.00")), v, portfolio(), mkt(), cfg)
    notional = out.proposal.proposed_position_size * out.proposal.proposed_entry
    assert D(1890) < notional <= D(1900)  # 95 % of the 20 % position limit; the risk budget alone would buy over 9000
    decision, order = fresh(cfg).submit_entry(out.proposal, out.market, kind=out.kind, now=v.now, marks={},
                                              expires_at=out.expires_at)
    assert decision.approved and order is not None, decision.violations


def test_confidence_never_changes_the_size(cfg):
    v, s = signal_at()
    low = copy.copy(s)
    object.__setattr__(low, "confidence_score", 0.01)
    a, b = (signal_to_intent(x, v, portfolio(), mkt(), cfg) for x in (s, low))
    assert a.proposal.proposed_position_size == b.proposal.proposed_position_size
    assert b.proposal.confidence_score == 0.01  # copied, descriptive only


def test_a_risk_rejection_is_stored_and_blocks_the_order(cfg):
    ex, dec, r = go(cfg, path(FILL_THEN_STOP), market=mkt(min_notional=D(5000)))
    assert r.rejected >= 1 and r.approved == 0 and not ex.orders and not ex.fills
    assert any("below_min_notional" in e.violations for e in ex.risk_events) and r.verified


def test_an_expired_signal_is_refused(cfg):
    v, s = signal_at()
    assert signal_to_intent(s, v, portfolio(), mkt(), cfg, settle_ms=6 * 3_600_000) == Diag.EXPIRED_SIGNAL
    assert not isinstance(signal_to_intent(s, v, portfolio(), mkt(), cfg, settle_ms=6 * 3_600_000 - 1), Diag)


def tampered(s, **over):
    c = copy.copy(s)
    for k, val in over.items():
        object.__setattr__(c, k, val)
    return c


@pytest.mark.parametrize("over", [
    dict(indicator_evidence=(), structure_evidence=()), dict(source_fingerprints=()), dict(invalidation_conditions=()),
])
def test_a_signal_without_provenance_is_refused(cfg, over):
    v, s = signal_at()
    assert signal_to_intent(tampered(s, **over), v, portfolio(), mkt(), cfg) == Diag.MISSING_PROVENANCE


def test_evidence_not_yet_available_is_refused(cfg):
    import dataclasses
    v, s = signal_at()
    late = dataclasses.replace(s.indicator_evidence[0], available_at_ms=int(v.now.timestamp() * 1000) + 1)
    assert signal_to_intent(tampered(s, indicator_evidence=(late,) + s.indicator_evidence[1:]), v, portfolio(),
                            mkt(), cfg) == Diag.MISSING_PROVENANCE


@pytest.mark.parametrize("market,over", [
    (mkt(tick_size=D(100)), {}),  # the entry rounds to 100, below the zone
    (mkt(), dict(take_profit_levels=())),
    (mkt(), dict(stop_loss=D("200"))),  # stop above the entry
])
def test_invalid_levels_are_refused(cfg, market, over):
    v, s = signal_at()
    assert signal_to_intent(tampered(s, **over), v, portfolio(), market, cfg) == Diag.INVALID_LEVELS


@pytest.mark.parametrize("market,equity", [(mkt(), 1), (mkt(step_size=D(100)), 10_000)])
def test_a_zero_sized_intent_is_refused(cfg, market, equity):
    v, s = signal_at()
    assert signal_to_intent(s, v, portfolio(equity), market, cfg) == Diag.ZERO_SIZE


def test_a_signal_for_another_symbol_is_refused(cfg):
    v, s = signal_at()
    assert signal_to_intent(s, v, portfolio(), BacktestMarket("ETHUSDT", rules(), D(1)), cfg) == Diag.INVALID_PROPOSAL


def test_the_same_signal_is_acted_on_once(cfg):
    ex = fresh(cfg)
    dec = make_decider(S, CONFIG, mkt(), ex, cfg)
    v = views(path(FILL_THEN_STOP))[7]
    assert len(dec(v)) == 1 and dec(v) == [] and codes(dec)[-1] is Diag.DUPLICATE_SIGNAL and len(dec.records) == 1


def test_a_held_position_and_a_pending_order_block_new_entries(cfg):
    ex, dec, r = go(cfg, path(FILL_THEN_STOP))
    assert Diag.POSITION_HELD in codes(dec) and len(dec.records) == 1  # filled at bar 8, signals keep coming
    ex2, dec2, r2 = go(cfg, path(NO_FILL))
    assert Diag.ORDER_PENDING in codes(dec2) and len(dec2.records) == 1 and not ex2.fills and r2.verified


def test_unsupported_strategies_are_refused_with_fixed_codes(cfg):
    v = views(path(FILL_THEN_STOP))[7]
    with pytest.raises(AdapterError) as a:
        view_to_context(v, "BTCUSDT", tcfg(require_higher_timeframe=True))
    assert a.value.code is Diag.UNSUPPORTED_MULTI_TIMEFRAME
    with pytest.raises(AdapterError) as b:
        view_to_context(v, "BTCUSDT", BreakoutConfig(strategy_id="breakout", strategy_version="1", config_version=1))
    assert b.value.code is Diag.UNSUPPORTED_STRATEGY
    with pytest.raises(AdapterError) as c:
        view_to_context(v, "ETHUSDT", CONFIG)  # nothing published for that symbol
    assert c.value.code is Diag.CONTEXT_UNAVAILABLE


# ---------------- look-ahead ---------------------------------------------------------------------------------------
def trace(cfg, bars, n):
    ex = fresh(cfg)
    dec = make_decider(S, CONFIG, mkt(), ex, cfg)
    out = []
    for v in views(bars, n):
        ctx = view_to_context(v, "BTCUSDT", CONFIG)
        out.append((v.now, ctx.source_fingerprints, ctx.lower.close, dec(v)))
    return out, dec.diagnostics[:n]


def test_identical_prefix_different_future_gives_identical_decisions(cfg):
    base = path(FILL_THEN_STOP)
    rally = lead() + [ohlc(8 + k, "109", "400", "108", "300") for k in range(4)]
    crash = lead() + [ohlc(8 + k, "109", "109", "1", "2") for k in range(4)]
    a, b = trace(cfg, base, 8), trace(cfg, rally, 8)
    assert a == b == trace(cfg, crash, 8)  # eight views share all their bars: same fingerprints, same intents
    assert trace(cfg, base, 10)[0][8:] != trace(cfg, crash, 10)[0][8:]  # and the futures really do differ


# ---------------- determinism and Decimal context ------------------------------------------------------------------
def whole(cfg):
    ex, dec, r = go(cfg, path(FILL_THEN_STOP))
    return (r, list(ex.fills), list(ex.ledger.entries), {k: dict(vars(o)) for k, o in ex.orders.items()},
            list(ex.order_events.events), list(dec.records), list(dec.diagnostics),
            [e.violations for e in ex.risk_events])


def ctx_state(c):
    return (c.prec, c.rounding, c.Emin, c.Emax, c.capitals, c.clamp, dict(c.traps), dict(c.flags))


def test_identical_runs_are_identical(cfg):
    assert whole(cfg) == whole(cfg)


@pytest.mark.parametrize("prec", [1, 3, 28, 80])
def test_results_do_not_depend_on_the_ambient_decimal_context(cfg, prec):
    base = whole(cfg)
    for rounding in (decimal.ROUND_UP, decimal.ROUND_DOWN, decimal.ROUND_HALF_UP, decimal.ROUND_HALF_EVEN,
                     decimal.ROUND_FLOOR):
        for trapped in (False, True):
            with decimal.localcontext() as c:
                c.prec, c.rounding = prec, rounding
                c.clear_flags()
                for t in list(c.traps):
                    c.traps[t] = False
                if trapped:
                    for t in (decimal.InvalidOperation, decimal.DivisionByZero, decimal.Overflow, decimal.Inexact,
                              decimal.Rounded):
                        c.traps[t] = True
                before = ctx_state(c)
                assert whole(cfg) == base
                assert ctx_state(decimal.getcontext()) == before


def test_a_positive_settle_margin_delays_the_fill_and_stays_consistent(cfg):
    m = timedelta(minutes=30)
    ex, dec, r = go(cfg, path(FILL_THEN_STOP), margin=m)
    [buy] = [f for f in ex.fills if f.side is Side.BUY]
    assert buy.at >= T0 + 10 * H and r.verified  # signal available at T0+8h30; bar 8 opens at T0+8h: skipped
    assert dec.records[0].at == T0 + 8 * H  # the view time; the order itself was submitted at +30 min


# ---------------- gaps found by mutation checks --------------------------------------------------------------------
def test_an_entry_rounded_below_the_zone_is_refused(cfg):
    v, s = signal_at()  # zone 108.66..109.34: a tick of 2 rounds the entry to 108, still above the stop, below the zone
    assert signal_to_intent(s, v, portfolio(), mkt(tick_size=D(2)), cfg) == Diag.INVALID_LEVELS
    assert not isinstance(signal_to_intent(s, v, portfolio(), mkt(tick_size=D(1)), cfg), Diag)


def test_a_changed_decision_is_a_different_trade(cfg):
    v, s = signal_at()
    other = tampered(s, content_fingerprint="0" * 64)
    a, b = (signal_to_intent(x, v, portfolio(), mkt(), cfg) for x in (s, other))
    assert a.proposal.trade_id != b.proposal.trade_id and a.proposal.trade_id.startswith("bt-")


def test_a_symbol_that_did_not_close_at_this_view_has_no_context(cfg):
    from dataclasses import replace
    eth = [replace(b, symbol="ETHUSDT") for b in lead()]  # ETH stops after bar 7, BTC goes on
    v = views(lead() + [ohlc(8 + k, "109", "110", "108", "109") for k in range(4)] + eth)[-1]
    assert v.latest("ETHUSDT") is not None and v.batches_seen == 12
    with pytest.raises(AdapterError) as e:
        view_to_context(v, "ETHUSDT", CONFIG)
    assert e.value.code is Diag.CONTEXT_UNAVAILABLE


def test_contradicting_evidence_is_kept_not_dropped(cfg):
    import dataclasses

    from tradeplat.strategies.contract import Stance
    v, s = signal_at()
    against = dataclasses.replace(s.indicator_evidence[0], stance=Stance.CONTRADICTS, name="against")
    out = signal_to_intent(tampered(s, contradicting_evidence=(against,)), v, portfolio(), mkt(), cfg)
    assert [e.claim for e in out.proposal.contradictory_evidence] == [against.explanation]


def test_the_market_snapshot_is_derived_from_published_bars_and_a_declared_spread():
    from tradeplat.backtest.adapter import _market
    v = views([flat(i, "100", v=10) for i in range(30)])[-1]
    m = _market(v, BacktestMarket("BTCUSDT", rules(), D("10")))
    assert m.quote_volume_24h == D(24_000)  # the 24 bars that closed in the last 24 h: 100 x 10 each
    assert (m.bid, m.ask) == (D("99.95"), D("100.05"))  # 10 bps declared spread, half each side


def test_the_strategy_reads_only_the_newest_candles(monkeypatch):
    import tradeplat.backtest.adapter as adapter

    view = views(path(FILL_THEN_STOP))[-1]
    everything = view_to_context(view, "BTCUSDT", CONFIG)
    monkeypatch.setattr(adapter, "LOOKBACK_BARS", len(everything.lower.close) - 5)
    newest = view_to_context(view, "BTCUSDT", CONFIG)
    assert list(newest.lower.close) == list(everything.lower.close)[5:]
