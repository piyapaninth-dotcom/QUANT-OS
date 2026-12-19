"""Execution failure and integration closure (M5-G4-B-D4-B4): execution-time reservations, combined held-position risk,
mid-bar rollback, same-bar protective collisions, fee-pool conservation after every partial step, and extreme-exponent
inputs through the whole exchange. Verified against the independent oracle (tests/exact_oracle.py) and, for the key
scenarios, across Decimal contexts."""
# ruff: noqa: E501, SLF001
import json
import os
import subprocess
import sys
import textwrap
from datetime import timedelta
from decimal import ROUND_DOWN, ROUND_HALF_EVEN, ROUND_UP
from decimal import Decimal as D
from fractions import Fraction as F
from pathlib import Path

import pytest

import tradeplat.paper.exchange as exm
from tests import exact_oracle as O
from tests.conftest import NOW
from tests.test_paper_execution_contexts import (
    LOOSE,
    H,
    Q,
    audit,
    build,
    fr,
    full_state,
    kinds,
    prop,
    run,
)
from tests.test_paper_numeric import POL, _bar
from tradeplat.core.schemas import MarketSnapshot, SymbolRules
from tradeplat.paper.bars import BarError
from tradeplat.paper.exchange import PaperExchange, Status
from tradeplat.paper.fills import Bar, OrderType, Side
from tradeplat.paper.ledger import FEES
from tradeplat.paper.numeric import NumericError, NumericPolicy

ROOT = Path(__file__).resolve().parents[1]
CONTEXTS = [(p, m, t) for p in (1, 3, 28, 80) for m in (ROUND_UP, ROUND_DOWN, ROUND_HALF_EVEN) for t in (False, True)]


def xbar(symbol, i, o, h, lo, c, v="100") -> Bar:
    return Bar(symbol, "1h", NOW + i * H, NOW + (i + 1) * H, D(o), D(h), D(lo), D(c), D(v), True)


def submit(ex, symbol, tid, now, kind=OrderType.MARKET, qty="0.010", marks=None):
    ts = {"price": now - timedelta(seconds=5), "orderbook": now - timedelta(seconds=10)}  # fresh at the submission time
    m = MarketSnapshot(symbol=symbol, bid=D("99999.9"), ask=D("100000.0"), quote_volume_24h=D("1e10"),
                       rules=SymbolRules(tick_size=D("0.1"), step_size=D("0.001"), min_qty=D("0.001"), max_qty=D(1000), min_notional=D(10)))
    d, o = ex.submit_entry(prop(trade_id=tid, symbol=symbol, proposed_position_size=qty, data_timestamps=ts), m, kind=kind,
                           now=now, marks=marks or {})
    assert d.approved, d.violations
    return o


def play_all(bars):
    def play(e):
        for b in bars:
            e.on_bar(b)
        return list(bars)
    return play


# ---- 1. several live BUY reservations at execution time ----------------------------------------------------------------
def reservations(cfg, cash):
    ex = PaperExchange(cfg.model_copy(update=LOOSE), D(cash), NOW, POL)
    submit(ex, "ETHUSDT", "t-00000002", NOW, OrderType.LIMIT, "0.012")  # reserves 1201.8
    submit(ex, "SOLUSDT", "t-00000003", NOW, OrderType.LIMIT, "0.010")  # reserves 1001.5
    ex.on_bar(xbar("ETHUSDT", 0, "100500", "101000", "99500", "100800", v="0.04"))  # fills 0.004 of 0.012 at the limit 100000

    def play(e):
        submit(e, "BTCUSDT", "t-00000001", NOW + H, OrderType.MARKET, "0.010", marks={"ETHUSDT": D("100800")})
        b = xbar("BTCUSDT", 1, "100000", "100500", "99500", "100200")
        e.on_bar(b)
        return [b]
    return ex, play


def sc_reservations_exactly_sufficient(cfg):
    return reservations(cfg, "3204.6005")


def sc_reservations_one_quantum_short(cfg):
    return reservations(cfg, "3204.60049999")


def test_execution_time_reservations_use_exact_remaining_fractions_and_exclude_only_the_candidates_own(cfg):
    ex, play = reservations(cfg, "3204.6005")
    # before the BTC entry: ETH holds remaining 0.008 of 0.012 (an exact fraction of its reservation), SOL holds all of it
    eth = ex.orders["t-00000002:entry"]
    want_eth = O.reservation(fr(eth.reserved_cash), fr(eth.remaining), fr(eth.qty))
    assert (fr(eth.reserved_cash), fr(eth.remaining), want_eth) == (F("1201.8"), F("0.008"), F("801.2"))
    assert ex._reserved() == want_eth + F("1001.5") == F("1802.7")
    cash_after_eth = fr(ex.cash)
    assert cash_after_eth == F("3204.6005") - F("400.4")  # 0.004 x 100000 + fee 0.4
    ex2, play2 = reservations(cfg, "3204.6005")
    bars = play2(ex2)
    # at the BTC fill: others = ETH 801.2 + SOL 1001.5; its own 1001.5 is excluded; free is exactly the outlay
    free = O.free_cash(cash_after_eth, F("801.2") + F("1001.5"), fr(POL.quote_quantum))
    gross = O.gross("BUY", F("0.01"), O.fill_price("BUY", F(100000), F(5), F(1, 10)), Q)
    outlay = gross + O.fee(gross, F("0.001"), Q)
    assert (free, outlay) == (F("1001.5005"), F("1001.5005")) and not O.insufficient_cash(outlay, free)
    btc = [f for f in ex2.fills if f.symbol == "BTCUSDT"]
    assert len(btc) == 1 and fr(btc[0].qty) == F("0.01") and bars


def test_one_quantum_short_is_refused_with_no_fill_and_no_posting(cfg):
    ex, play = reservations(cfg, "3204.60049999")
    before = [e.entry_id for e in ex.ledger.entries]
    play(ex)
    assert not [f for f in ex.fills if f.symbol == "BTCUSDT"]
    assert [e.entry_id for e in ex.ledger.entries] == before + []  # only the ETH fill (and the deposit) were ever posted
    [(kind, v)] = [k for k in kinds(ex) if k[0] == "ENTRY_REFUSED_AT_FILL"]
    assert v == ("insufficient_cash",) and ex.orders["t-00000001:entry"].status is Status.CANCELED
    free = O.free_cash(F("3204.60049999") - F("400.4"), F("1802.7"), fr(POL.quote_quantum))
    assert free == F("1001.50049999") and O.insufficient_cash(F("1001.5005"), free)
    assert ex.reconcile() == []


# ---- 2. combined held-position risk -----------------------------------------------------------------------------------------
def partial_then_gap(cfg, update, open1, tp="300000"):
    ex, _ = build(cfg, update=update, proposed_take_profit=tp)
    bars = [xbar("BTCUSDT", 0, "100000", "100500", "99500", "100200", v="0.04"),
            xbar("BTCUSDT", 1, open1, str(int(open1) + 1000), str(int(open1) - 1000), str(int(open1) + 500), v="0.04"),
            xbar("BTCUSDT", 2, "90000", "90500", "88000", "89000")]
    return ex, play_all(bars)


def sc_combined_exposure(cfg):
    return partial_then_gap(cfg, dict(max_risk_per_trade_pct=D(100), max_position_notional_pct=D("10.5")), "150000")


def sc_combined_stop_risk(cfg):
    return partial_then_gap(cfg, dict(max_risk_per_trade_pct=D("0.892")), "120000")  # budget ~89.91: between 89.71 (pool ignored) and 90.11 (pool counted)


def test_the_combined_position_not_the_remainder_alone_decides_exposure(cfg):
    ex, play = sc_combined_exposure(cfg)
    bars = play(ex)
    buy = ex.fills[0]
    price1 = O.fill_price("BUY", F(150000), F(5), F(1, 10))
    gross0 = O.gross("BUY", fr(buy.qty), fr(buy.price), Q)
    equity = F(10000) - gross0 - O.fee(gross0, F("0.001"), Q) + F("0.004") * price1  # held 0.004 valued at the candidate's price
    kw = dict(total_pct=F(50), symbol_pct=F(25), correlated_pct=F(35), max_positions=3, groups=[], position_pct=F("10.5"))
    combined, alone = F("0.008") * price1, F("0.004") * price1
    assert O.exposure_codes("BTCUSDT", combined, equity, [], **kw) == ["position_notional_too_large"]
    assert O.exposure_codes("BTCUSDT", alone, equity, [], **kw) == []  # the remainder alone would have passed
    [(kind, v)] = kinds(ex)
    assert kind == "ENTRY_REFUSED_AT_FILL" and v == ("position_notional_too_large",)
    assert ex.orders["t-00000001:entry"].status is Status.CANCELED and fr(ex.positions["BTCUSDT"].qty) == 0
    # the protective stop (sized 0.010 at submission) sells only the 0.004 actually held, once the entry remainder is gone
    assert [(f.side, fr(f.qty)) for f in ex.fills] == [(Side.BUY, F("0.004")), (Side.SELL, F("0.004"))] and bars
    audit(ex, bars, cfg)
    assert ex.reconcile() == []


def test_the_combined_stop_risk_uses_the_held_cost_the_fee_pool_and_the_candidate(cfg):
    ex, play = sc_combined_stop_risk(cfg)
    bars = play(ex)
    price1 = O.fill_price("BUY", F(120000), F(5), F(1, 10))
    g0, g1 = O.gross("BUY", F("0.004"), F(100050), Q), O.gross("BUY", F("0.004"), price1, Q)
    f0, f1 = O.fee(g0, F("0.001"), Q), O.fee(g1, F("0.001"), Q)
    equity = F(10000) - g0 - f0 + F("0.004") * price1
    budget = O.risk_budget(equity, F("0.892"))
    combined = O.stop_risk_exceeds(g0 + g1, f0 + f1, F("0.008"), F(99000), F("0.001"), budget)
    alone = O.stop_risk_exceeds(g1, f1, F("0.004"), F(99000), F("0.001"), budget)
    assert combined and not alone  # only the combined position breaches the exact execution-time budget
    no_pool = O.stop_risk_exceeds(g0 + g1, f1, F("0.008"), F(99000), F("0.001"), budget)  # held entry fee forgotten
    assert not no_pool and F("0.892") == F(892, 1000)  # so the held fee pool is what tips the decision
    [(kind, v)] = kinds(ex)
    assert kind == "ENTRY_REFUSED_AT_FILL" and v == ("stop_risk_exceeds_budget",)
    audit(ex, bars, cfg)


# ---- 3. mid-bar rollback ---------------------------------------------------------------------------------------------------
def _boom(*a, **k):
    raise RuntimeError("injected")


def two_fill_exchange(cfg, policy=POL):
    ex, _ = build(cfg, policy=policy)
    ex.on_bar(_bar(0, "100000", "100500", "99500", "100200", v="0.04"))  # partial entry: 0.004 of 0.010
    return ex


BAR2 = ("101000", "104000", "100500", "103500")  # one bar, two fills: the entry remainder buys, then the take-profit sells


def baseline_after_bar(cfg):
    ex = two_fill_exchange(cfg)
    ex.on_bar(_bar(1, *BAR2))
    return ex


def retry_matches_baseline(ex, cfg):
    ex.on_bar(_bar(1, *BAR2))
    ref = baseline_after_bar(cfg)
    assert full_state(ex) == full_state(ref) and ex.reconcile() == []
    assert [f.side for f in ex.fills] == [Side.BUY, Side.BUY, Side.SELL] and len({f.fill_id for f in ex.fills}) == 3
    audit(ex, [_bar(0, "100000", "100500", "99500", "100200", v="0.04"), _bar(1, *BAR2)], cfg)


def test_the_baseline_two_fill_bar_really_has_two_fills_in_one_bar(cfg):
    ex = baseline_after_bar(cfg)
    assert [f.at for f in ex.fills][1] == [f.at for f in ex.fills][2] and len(ex.fills) == 3


def test_a_failure_after_the_first_ledger_posting_restores_everything(cfg):
    ex = two_fill_exchange(cfg)
    pre = full_state(ex)
    orig, calls = ex.ledger.post, [0]

    def post(entry):
        calls[0] += 1
        if calls[0] == 2:
            raise RuntimeError("injected")
        return orig(entry)
    ex.ledger.post = post
    with pytest.raises(RuntimeError):
        ex.on_bar(_bar(1, *BAR2))
    del ex.ledger.post
    assert calls[0] == 2 and full_state(ex) == pre and not ex.halted  # an ordinary error is not a numeric halt
    retry_matches_baseline(ex, cfg)


@pytest.mark.parametrize("when", ["before_budget", "after_budget"])
def test_a_failure_around_the_execution_budget_insertion_restores_everything(cfg, when):
    ex = two_fill_exchange(cfg)
    pre = full_state(ex)
    orig = ex._note_budget

    def note(fid, budget):
        if when == "before_budget":
            raise RuntimeError("injected")  # position, fee pool and ledger already updated for the first fill
        orig(fid, budget)
        raise RuntimeError("injected")  # the budget is already inserted
    ex._note_budget = note
    with pytest.raises(RuntimeError):
        ex.on_bar(_bar(1, *BAR2))
    del ex._note_budget
    assert full_state(ex) == pre and set(ex._fill_budgets) == {ex.fills[0].fill_id}
    retry_matches_baseline(ex, cfg)


@pytest.mark.parametrize("target", ["_bars", "_checkpoint", "_bound_timeframe"])  # the last is written AFTER the checkpoint advanced
def test_a_failure_during_final_bar_publication_leaves_no_fingerprint_or_checkpoint(cfg, target):
    ex = two_fill_exchange(cfg)
    pre = full_state(ex)

    class Failing(dict):
        armed = True

        def __setitem__(self, k, v):
            if self.armed:
                raise RuntimeError("injected")
            super().__setitem__(k, v)
    f = Failing(getattr(ex, target))
    setattr(ex, target, f)
    with pytest.raises(RuntimeError):
        ex.on_bar(_bar(1, *BAR2))
    f.armed = False
    assert full_state(ex) == pre
    retry_matches_baseline(ex, cfg)


def test_a_failure_after_a_risk_event_insertion_restores_the_event_registry(cfg, monkeypatch):
    from tests.test_paper_regression import ENTRY_BAR, STOP_GAP
    ex, _ = build(cfg, kind=OrderType.LIMIT)
    ex.on_bar(_bar(0, *ENTRY_BAR))
    pre = full_state(ex)
    orig = exm.record

    def record_then_die(*a, **k):
        orig(*a, **k)
        raise KeyboardInterrupt  # not an Exception: the stop-gap reporter must not swallow it, the bar must undo
    monkeypatch.setattr(exm, "record", record_then_die)
    with pytest.raises(KeyboardInterrupt):
        ex.on_bar(_bar(1, *STOP_GAP))
    monkeypatch.undo()
    assert full_state(ex) == pre and not ex.risk_events and not ex._event_ids
    ex.on_bar(_bar(1, *STOP_GAP))
    assert len(ex.risk_events) == 1 and [f.side for f in ex.fills] == [Side.BUY, Side.SELL] and ex.reconcile() == []


def test_a_numeric_error_after_the_first_fill_rolls_both_back_and_keeps_its_halt(cfg):
    tight = NumericPolicy(D("1e-8"), D("1e9"), D("1000"), D("1e12"))  # largest fill value 1000: the 1030 take-profit is too big
    ex = two_fill_exchange(cfg, policy=tight)
    pre_fills, pre_entries = list(ex.fills), list(ex.ledger.entries)
    pre_pos = {k: repr(v) for k, v in ex.positions.items()}
    with pytest.raises(NumericError):
        ex.on_bar(_bar(1, *BAR2))
    assert ex.halted and ex.fills == pre_fills and ex.ledger.entries == pre_entries
    assert {k: repr(v) for k, v in ex.positions.items()} == pre_pos and not any("t-00000001:entry:BTCUSDT:1h:2026-12-06T13" in k for k in ex._bars)
    assert [k for k, _ in kinds(ex)].count("NUMERIC_HALT") == 1 and ex.reconcile() == []


# ---- 4. the same-bar protective collision ---------------------------------------------------------------------------------
def collision(cfg, volume):
    ex, _ = build(cfg)
    bars = [_bar(0, "100000", "100500", "99500", "100200"), _bar(1, "101000", "104000", "98000", "100000", v=volume)]
    return ex, play_all(bars)


def sc_collision_full_volume(cfg):
    return collision(cfg, "100")


def sc_collision_capped_volume(cfg):
    return collision(cfg, "0.04")


def test_a_bar_touching_stop_and_take_profit_serves_the_stop_first_and_cancels_the_sibling(cfg):
    ex, play = collision(cfg, "100")
    bars = play(ex)
    stop_price = O.fill_price("SELL", F(99000), F(5), F(1, 10))  # the stop level 99000 less slippage: the open 101000 is above it
    assert [(f.side, fr(f.qty), fr(f.price)) for f in ex.fills][1] == (Side.SELL, F("0.01"), stop_price) and stop_price == F("98950.5")
    assert ex.orders["t-00000001:sl"].status is Status.FILLED and ex.orders["t-00000001:tp"].status is Status.CANCELED
    assert not ex.positions["BTCUSDT"].qty and (ex.positions["BTCUSDT"].cost, ex.positions["BTCUSDT"].entry_fees) == (0, 0)
    audit(ex, bars, cfg)
    state = full_state(ex)
    assert ex.on_bar(bars[1]) == [] and full_state(ex) == state  # replay: no duplicate fill


def test_with_limited_volume_the_stop_takes_the_capacity_and_the_take_profit_gets_none(cfg):
    ex, play = collision(cfg, "0.04")
    bars = play(ex)
    assert [(f.side, fr(f.qty)) for f in ex.fills] == [(Side.BUY, F("0.01")), (Side.SELL, F("0.004"))]  # cap 0.04 x 0.1
    assert ex.orders["t-00000001:sl"].status is Status.PARTIALLY_FILLED and ex.orders["t-00000001:tp"].status is Status.OPEN
    p = ex.positions["BTCUSDT"]
    assert fr(p.qty) == F("0.006") and fr(p.entry_fees) > 0 and ex.ledger.balance(FEES) > 0
    audit(ex, bars, cfg)
    state = full_state(ex)
    assert ex.on_bar(bars[1]) == [] and full_state(ex) == state and ex.reconcile() == []


# ---- 5. fee-pool conservation after every partial step ------------------------------------------------------------------------
def test_the_fee_pool_is_conserved_after_every_partial_buy_and_sell(cfg):
    from tests.test_paper_execution_contexts import sc_eight_decimal_partial_lifecycle
    ex, _ = sc_eight_decimal_partial_lifecycle(cfg)
    bars = [_bar(0, "100000.12345678", "100500", "99500", "100200"), _bar(1, "101000.5", "104000", "100500", "103500", v="0.005"),
            _bar(2, "101000.5", "104000", "100500", "103500", v="0.005"), _bar(3, "101000.5", "104000", "100500", "103500")]
    seen = []
    for b in bars:
        ex.on_bar(b)
        seen.append(b)
        audit(ex, seen, cfg)  # recomputes cost, pool, cash, P&L and every posted line and meta from the oracle, each step
        paid = sum((fr(f.fee) for f in ex.fills if f.side is Side.BUY), F(0))
        allocated = sum((fr(dict(ex.ledger._by_id[f.fill_id].meta)["allocated_entry_fee"]) for f in ex.fills if f.side is Side.SELL), F(0))
        assert allocated + fr(ex.positions["BTCUSDT"].entry_fees) == paid  # attributed + held = posted, at every step
    p = ex.positions["BTCUSDT"]
    assert (p.qty, p.cost, p.entry_fees) == (0, 0, 0) and len([f for f in ex.fills if f.side is Side.SELL]) == 3


# ---- 6. context equivalence of the key combined scenarios -----------------------------------------------------------------------
KEY = [sc_reservations_exactly_sufficient, sc_reservations_one_quantum_short, sc_combined_exposure, sc_combined_stop_risk,
       sc_collision_full_volume, sc_collision_capped_volume]


@pytest.mark.parametrize("scenario", KEY, ids=lambda s: s.__name__)
def test_the_key_combined_scenarios_are_identical_in_every_context(cfg, scenario):
    ref = run(scenario, cfg)[2]
    for ctx in CONTEXTS:
        assert run(scenario, cfg, ctx)[2] == ref, ctx


# ---- 7. extreme exponents through the whole exchange (isolated, hard time limit) ------------------------------------------------
PROBES = textwrap.dedent('''
    import json, sys
    sys.path.insert(0, ROOT)
    from datetime import UTC, datetime
    from decimal import Decimal as D
    from pathlib import Path
    from dataclasses import replace
    from tests.test_paper_execution_contexts import build, prop, market
    from tests.test_paper_numeric import _bar
    from tests.test_paper_regression import ENTRY_BAR
    from tests.conftest import NOW
    from tradeplat.core.config import load_risk_config
    from tradeplat.core.schemas import TradeProposal
    from tradeplat.paper.fills import Bar, OrderType
    from tradeplat.paper.ledger import Entry, Line
    cfg = load_risk_config(Path(ROOT) / "config" / "risk.toml")
    HUGE = D("1E+%d" % E)
    out = {}

    def light(ex):
        return repr(([(e.entry_id, e.lines, e.meta) for e in ex.ledger.entries], list(ex.fills), [repr(o) for o in ex.orders.values()],
                     {k: repr(p) for k, p in ex.positions.items()}, sorted(ex._bars.items()), ex.risk_events, ex.halted))

    def probe(name, ex, fn):
        before = light(ex)
        try:
            fn()
            out[name] = ["NO ERROR", ""]
        except Exception as e:
            out[name] = [type(e).__name__, str(e)]
        out[name + " unchanged"] = light(ex) == before
        out[name + " halted"] = ex.halted

    ex, _ = build(cfg, kind=OrderType.LIMIT)
    bad = replace(_bar(0, *ENTRY_BAR), open=HUGE, high=HUGE, low=HUGE, close=HUGE)
    probe("bar admission", ex, lambda: ex.on_bar(bad))
    ex2 = build(cfg, kind=OrderType.LIMIT)[0]
    ex2.on_bar(_bar(0, *ENTRY_BAR))
    p = prop(trade_id="t-00000009", symbol="ETHUSDT", proposed_entry="100000", proposed_stop_loss="99000", proposed_take_profit="103000")
    m = market()
    object.__setattr__(p, "proposed_entry", HUGE)
    probe("proposal evaluation", ex2, lambda: ex2.submit_entry(p, m.model_copy(update={"symbol": "ETHUSDT"}), kind=OrderType.LIMIT, now=NOW, marks={"BTCUSDT": D(1)}))
    probe("ledger posting", ex2, lambda: ex2.ledger.post(Entry("x", NOW, "m", (Line("CASH", debit=HUGE), Line("X", credit=D(1))))))
    ex3 = build(cfg, kind=OrderType.LIMIT)[0]
    ex3.on_bar(_bar(0, *ENTRY_BAR))
    ln = ex3.ledger.entries[1].lines
    ex3.ledger.entries[1] = Entry(ex3.ledger.entries[1].entry_id, NOW, "m", (replace(ln[0], debit=HUGE),) + ln[1:], ex3.ledger.entries[1].meta)
    probe("reconcile tampered ledger", ex3, lambda: out.__setitem__("findings ledger", ex3.reconcile()))
    ex4 = build(cfg, kind=OrderType.LIMIT)[0]
    ex4.on_bar(_bar(0, *ENTRY_BAR))
    object.__setattr__(ex4.fills[0], "price", HUGE)
    probe("reconcile tampered fill", ex4, lambda: out.__setitem__("findings fill", ex4.reconcile()))
    out["fills after"] = len(ex4.fills)
    print(json.dumps(out))
''')


def test_extreme_exponents_fail_fast_with_fixed_errors_leave_no_partial_state_and_never_resume(cfg):
    e = int(os.environ.get("RESOURCE_PROBE_EXPONENT", "999999999"))
    r = subprocess.run([sys.executable, "-I", "-c", f"ROOT = {str(ROOT)!r}\nE = {e}\n" + PROBES],  # noqa: S603
                       capture_output=True, text=True, timeout=90, cwd=ROOT)
    assert r.returncode == 0, r.stderr[-1500:]
    out = json.loads(r.stdout.strip().splitlines()[-1])
    assert out["bar admission"][0] == "BarError" and out["proposal evaluation"][0] == "ValueError"
    assert out["proposal evaluation"][1] == "numeric operand outside the resource limits"
    assert out["ledger posting"] == ["LedgerError", "invalid amount"]
    for name in ("bar admission", "proposal evaluation", "ledger posting"):
        assert out[name + " unchanged"] and not out[name + " halted"], name  # nothing partial, no halt, no resume
        assert str(e) not in out[name][1]
    assert out["findings ledger"] == ["ledger: invalid_amount", "journal: amount_invalid@1", "journal: replay_incomplete", "journal: comparison_skipped"]
    assert "fills: invalid_fill_values" in out["findings fill"] and out["fills after"] == 1
    assert not any(str(e) in f for f in out["findings ledger"] + out["findings fill"]) and not out["reconcile tampered fill halted"]


def test_the_unused_import_guard():
    assert BarError and NumericError  # the error classes the probes above are asserted against by name
