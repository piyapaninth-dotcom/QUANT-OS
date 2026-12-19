"""G1-C final accounting regression (M5-B1-RISK-G1-C-E-B). Test-only: every scenario goes through public methods."""
from decimal import Decimal as D

import pytest

import tradeplat.paper.exchange as mod
from tests.conftest import NOW, proposal_dict
from tests.test_paper_numeric import POL, _bar, _blocked, _market, _setup
from tradeplat.core.schemas import TradeProposal
from tradeplat.paper.exchange import PaperExchange
from tradeplat.paper.fills import OrderType, Side
from tradeplat.paper.ledger import FEES
from tradeplat.paper.numeric import NumericError, NumericPolicy

Q = D("1e-8")
H = _bar(1, "1", "1", "1", "1").open_time - _bar(0, "1", "1", "1", "1").open_time
STOP_GAP = ("90000", "90500", "88000", "89000")  # gaps through the 99000 stop: one STOP_GAP_LOSS event
ENTRY_BAR = ("100500", "101000", "99900", "100800")


# ---- numeric boundaries --------------------------------------------------------------------------------------------
def test_check_amount_accepts_exactly_max_balance_and_refuses_one_quantum_more():
    top = POL.max_balance
    assert POL.check_amount(top, "cash") == top and POL.check_amount(-top, "cash") == -top  # signed, symmetric
    for bad in (top + Q, -top - Q):
        with pytest.raises(NumericError, match="out of bounds"):
            POL.check_amount(bad, "cash")


def test_check_amount_refuses_values_off_the_quote_grid_and_names_the_account():
    for bad in (D("1e-9"), D("0.123456789"), D("-1e-9")):
        with pytest.raises(NumericError, match="not a multiple"):
            POL.check_amount(bad, "cash")
    # the fee pool is checked with the same rule; through public methods the position cost (always larger than its
    # fees) reaches the limit first, so the pool boundary is exercised directly here
    assert POL.check_amount(POL.max_balance, "entry fee pool") == POL.max_balance
    with pytest.raises(NumericError, match="entry fee pool"):
        POL.check_amount(POL.max_balance + Q, "entry fee pool")


def test_initial_cash_exactly_at_the_limit_is_accepted_and_one_quantum_more_is_not(cfg):
    tight = NumericPolicy(Q, D(10_000), D(10_000), D(10_000))
    assert PaperExchange(cfg, D(10_000), NOW, tight).cash == D(10_000)
    with pytest.raises(NumericError):
        PaperExchange(cfg, D(10_000) + Q, NOW, tight)


def _tp_run(cfg, max_balance):
    ex, _ = _setup(cfg, NumericPolicy(Q, D(10_000), D(10_000), max_balance))
    ex.on_bar(_bar(0, *ENTRY_BAR))
    before = (ex.cash, len(ex.ledger.entries), len(ex.fills))
    return ex, before


def test_a_take_profit_lifting_cash_exactly_to_max_balance_is_accepted_one_quantum_less_is_refused(cfg):
    big, _ = _tp_run(cfg, D("1e12"))
    big.on_bar(_bar(1, "104000", "104500", "103500", "104200"))
    top = big.cash  # the cash this public sequence ends with
    assert top > D(10_000) and big.reconcile() == []
    exact_ex, _ = _tp_run(cfg, top)
    exact_ex.on_bar(_bar(1, "104000", "104500", "103500", "104200"))
    assert exact_ex.cash == top and exact_ex.reconcile() == [] and not exact_ex.halted
    short, before = _tp_run(cfg, top - Q)
    with pytest.raises(NumericError):
        short.on_bar(_bar(1, "104000", "104500", "103500", "104200"))
    assert (short.cash, len(short.ledger.entries), len(short.fills)) == before and short.halted


# ---- invariants after every bar -------------------------------------------------------------------------------------
def _invariants(ex, initial):
    assert ex.reconcile() == [] and ex.ledger.is_balanced()
    cash = initial
    for f in ex.fills:  # written separately from reconcile(): straight from the fills
        g = POL.gross(f.side, f.qty, f.price)
        cash += (g - f.fee) if f.side is Side.SELL else -(g + f.fee)
    assert cash == ex.cash
    assert ex.ledger.balance(FEES) == sum((f.fee for f in ex.fills), D(0))
    for p in ex.positions.values():
        if p.qty == 0:
            assert p.cost == 0 and p.entry_fees == 0  # flat means flat: no leftover cost or fee pool
    assert {f.order_id for f in ex.fills if f.side is Side.BUY} <= set(ex._lifecycles)


def _entry(ex, trade_id):
    return ex.submit_entry(TradeProposal(**proposal_dict(trade_id=trade_id, proposed_position_size="0.010",
                                                         proposed_take_profit="130000")),
                           _market("0.001", "0.1"), kind=OrderType.MARKET, now=NOW, marks={})[1]


def test_two_lifecycles_on_one_symbol_stay_consistent_after_every_bar(cfg):
    ex = PaperExchange(cfg, D(10_000), NOW, POL)
    step = lambda bar: (ex.on_bar(bar), _invariants(ex, D(10_000)))  # noqa: E731
    a = _entry(ex, "t-00000001")
    step(_bar(0, "100000", "100500", "99500", "100200", v="0.04"))  # partial entry 0.004
    step(_bar(1, "100200", "100500", "99500", "100200", v="0.04"))  # another 0.004
    ex.cancel(a.order_id, action_id="a", at=NOW, actor="test")  # drop the unfilled 0.002
    ex.close_position("BTCUSDT", NOW + 2 * H, action_id=str(NOW + 2 * H), actor="t")
    step(_bar(2, "100300", "100500", "99500", "100200", v="0.03"))  # partial exit 0.003
    step(_bar(3, "100300", "100500", "99500", "100200", v="5"))  # final exit
    pos = ex.positions["BTCUSDT"]
    assert pos.qty == 0 and (pos.cost, pos.entry_fees) == (0, 0)
    a_fills, a_budgets, a_life = len(ex.fills), dict(ex._fill_budgets), ex._lifecycles[a.order_id]
    b = _entry(ex, "t-00000002")
    assert b.order_id != a.order_id
    step(_bar(4, "100000", "100500", "99500", "100200", v="0.04"))
    first_b = ex.fills[a_fills]
    assert first_b.order_id == b.order_id and pos.entry_fees == first_b.fee  # nothing inherited from A
    assert {k: v for k, v in ex._fill_budgets.items() if k in a_budgets} == a_budgets
    assert ex._lifecycles[a.order_id] == a_life and set(ex._fill_budgets) - set(a_budgets) == {first_b.fill_id}
    ex.cancel(b.order_id, action_id="a", at=NOW, actor="test")
    ex.close_position("BTCUSDT", NOW + 5 * H, action_id=str(NOW + 5 * H), actor="t")
    step(_bar(5, "100200", "100500", "99500", "100200", v="0.02"))
    step(_bar(6, "100200", "100500", "99500", "100200", v="5"))
    assert pos.qty == 0 and set(ex._lifecycles) == {a.order_id, b.order_id}
    assert len({f.fill_id for f in ex.fills}) == len(ex.fills)


# ---- the approval is fixed at submission ---------------------------------------------------------------------------
def test_the_approval_evidence_survives_cash_changes_and_the_report_uses_it(cfg):
    ex, order = _setup(cfg)
    life = ex._lifecycles[order.order_id]
    captured = (life.submission_equity, life.submission_budget, life.risk_config_sha256, life.entry_order_id)
    ex.on_bar(_bar(0, *ENTRY_BAR))
    cash_after_entry = ex.cash
    assert cash_after_entry != D(10_000)  # cash really moved
    ex.on_bar(_bar(1, *STOP_GAP))
    assert ex.cash != cash_after_entry and ex.cash < D(10_000) and ex._lifecycles[order.order_id] is life
    assert captured == (life.submission_equity, life.submission_budget, life.risk_config_sha256, life.entry_order_id)
    [ev] = ex.risk_events
    ev_ = dict(ev.evidence)
    assert ev_["submission_budget"] == "50" and ev_["submission_equity"] == "10000"
    assert D(ev_["submission_budget"]) > D("0.005") * ex.cash  # the budget on today's cash would be smaller
    assert ex.reconcile() == []


# ---- failure injection: whole-bar rollback and a clean retry --------------------------------------------------------
def _state(ex):
    return (list(ex.ledger.entries), set(ex.ledger._by_id), {k: dict(vars(o)) for k, o in ex.orders.items()},
            {k: id(o) for k, o in ex.orders.items()}, {k: (id(p), p.qty, p.cost, p.entry_fees)
                                                       for k, p in ex.positions.items()},
            list(ex.fills), dict(ex._fill_budgets), list(ex.risk_events), dict(ex._event_ids),
            list(ex.reporting_failures), set(ex._bars), dict(ex._marks), ex.halted, dict(ex._lifecycles))


class _FailingMarks(dict):
    def __setitem__(self, k, v):
        raise RuntimeError("injected")


def _inject(ex, monkeypatch, name):
    if name == "ledger_post":  # the entry is posted, THEN the failure: the worst place for the idempotency index
        real = ex.ledger.post

        def post(e):
            real(e)
            raise RuntimeError("injected")
        monkeypatch.setattr(ex.ledger, "post", post)
    elif name == "after_position_and_pool":  # Fill is built after qty, cost and the fee pool were updated
        monkeypatch.setattr(mod, "Fill", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("injected")))
    elif name == "budget":
        real_b = ex._note_budget

        def note(*a, **k):
            real_b(*a, **k)
            raise RuntimeError("injected")
        monkeypatch.setattr(ex, "_note_budget", note)
    elif name == "event":  # the stop-gap event is recorded, THEN the failure
        real_r = ex._record_stop_gap_loss

        def rec(*a, **k):
            real_r(*a, **k)
            raise RuntimeError("injected")
        monkeypatch.setattr(ex, "_record_stop_gap_loss", rec)
    else:  # bar_end: everything succeeded, the final bookkeeping fails
        monkeypatch.setattr(ex, "_marks", _FailingMarks(ex._marks))


@pytest.mark.parametrize(("name", "bar_no"), [
    ("ledger_post", 0), ("ledger_post", 1), ("after_position_and_pool", 0), ("after_position_and_pool", 1),
    ("budget", 0), ("event", 1), ("bar_end", 0), ("bar_end", 1)])
def test_an_ordinary_failure_rolls_the_whole_bar_back_and_the_retry_applies_it_exactly_once(
        cfg, monkeypatch, name, bar_no):
    ex, _ = _setup(cfg)
    if bar_no == 1:
        ex.on_bar(_bar(0, *ENTRY_BAR))
    bar = _bar(bar_no, *(ENTRY_BAR if bar_no == 0 else STOP_GAP))
    before, n_fills, n_events = _state(ex), len(ex.fills), len(ex.risk_events)
    marks = ex._marks
    _inject(ex, monkeypatch, name)
    with pytest.raises(RuntimeError, match="injected"):
        ex.on_bar(bar)
    if name == "bar_end":
        monkeypatch.setattr(ex, "_marks", marks)  # put the real dict back before comparing
    assert _state(ex) == before  # EVERYTHING, including the ledger idempotency index and the processed-bar keys
    assert not any(f.endswith(bar.key) for f in ex.ledger._by_id)  # no stale fill id left behind
    monkeypatch.undo()
    [fill] = ex.on_bar(bar)
    assert len(ex.fills) == n_fills + 1 and ex.fills[-1] is fill
    assert sum(1 for e in ex.ledger.entries if e.entry_id == fill.fill_id) == 1  # posted exactly once
    assert ex.on_bar(bar) == [] and len(ex.fills) == n_fills + 1  # and a third try changes nothing
    assert len(ex.risk_events) == n_events + (1 if bar_no == 1 else 0)
    _invariants(ex, D(10_000))


def test_a_numeric_failure_rolls_back_but_keeps_the_halt(cfg):
    ex, _ = _setup(cfg, NumericPolicy(Q, D(10_000), D("100"), D("1e12")))  # max fill value 100: the entry is too big
    before = _state(ex)
    with pytest.raises(NumericError):
        ex.on_bar(_bar(0, *ENTRY_BAR))
    after = _state(ex)
    same = (0, 1, 4, 5, 6, 9, 10, 11, 13)  # everything except orders, the halt flag and the halt events
    assert [after[i] for i in same] == [before[i] for i in same]
    assert ex.halted and not before[12]  # the deliberate halt
    kinds = [e.kind.value for e in ex.risk_events]
    assert kinds == ["HALT_ENTRY_CANCELLED", "NUMERIC_HALT"]  # written after the rollback
    assert all(o.filled_qty == 0 for o in ex.orders.values())  # the halt only cancels the pending entry
    assert ex.orders["t-00000001:entry"].status.value == "CANCELED" and ex.reconcile() == []


# ---- reporting failures persist ------------------------------------------------------------------------------------
def test_a_diagnostic_failure_survives_later_bars_and_blocks_nothing(cfg, monkeypatch):
    ex, _ = _setup(cfg)
    ex.on_bar(_bar(0, *ENTRY_BAR))
    monkeypatch.setattr(mod, "record", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("secret /x")))
    ex.on_bar(_bar(1, *STOP_GAP))
    monkeypatch.undo()
    for i in range(2, 6):
        ex.on_bar(_bar(i, "90000", "90500", "89500", "90000"))
    [failure] = ex.reporting_failures
    assert failure.kind == "diagnostic" and failure.message == "RuntimeError"
    assert not ex.integrity_blocked and not ex.entries_blocked
    assert any("reporting: diagnostic" in p for p in ex.reconcile())  # still visible, never silent
    decision, new = ex.submit_entry(TradeProposal(**proposal_dict(trade_id="t-00000002", proposed_entry="90000",
                                                                  proposed_stop_loss="89100",
                                                                  proposed_take_profit="92700")),
                                    _market("0.001", "0.1"), kind=OrderType.LIMIT, now=NOW, marks={})
    assert decision.approved and new is not None  # an ordinary diagnostic does not stop trading


def test_an_integrity_failure_survives_later_bars_and_keeps_blocking(cfg):
    from tradeplat.paper.exchange import AccountingIntegrityError

    ex, _ = _blocked(cfg)
    for i in range(2, 6):
        ex.on_bar(_bar(i, "90000", "90500", "89500", "90000"))
    ex.on_bar(_bar(1, *STOP_GAP))  # the committed bar replayed
    [failure] = ex.reporting_failures
    assert failure.kind == "accounting_integrity" and ex.integrity_blocked and ex.entries_blocked
    decision, new = ex.submit_entry(TradeProposal(**proposal_dict(trade_id="t-00000002")), _market("0.001", "0.1"),
                                    kind=OrderType.LIMIT, now=NOW, marks={})
    assert new is None and not decision.approved
    ex.halt(now=NOW)
    with pytest.raises(AccountingIntegrityError):
        ex.resume()
    assert any("reporting: accounting_integrity" in p for p in ex.reconcile())


def test_a_rolled_back_integrity_failure_leaves_no_stale_block_and_the_retry_records_it_once(cfg, monkeypatch):
    ex, _ = _setup(cfg)
    ex.on_bar(_bar(0, *ENTRY_BAR))
    del ex.ledger._by_id[ex.fills[0].fill_id]  # the entry fill lost its ledger entry: the stop report will fail
    real = ex._record_stop_gap_loss

    def report_then_crash(*a, **k):
        real(*a, **k)
        assert ex.integrity_blocked  # the failure was recorded...
        raise RuntimeError("injected")  # ...and then the bar failed
    monkeypatch.setattr(ex, "_record_stop_gap_loss", report_then_crash)
    with pytest.raises(RuntimeError):
        ex.on_bar(_bar(1, *STOP_GAP))
    assert ex.reporting_failures == [] and not ex.integrity_blocked and not ex.entries_blocked
    monkeypatch.undo()
    ex.on_bar(_bar(1, *STOP_GAP))
    assert len(ex.reporting_failures) == 1 and ex.integrity_blocked
