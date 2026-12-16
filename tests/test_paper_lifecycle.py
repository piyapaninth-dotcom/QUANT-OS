"""Journal provenance and lifecycle identity (M5-G3-C-B): every deposit and fill carries validated evidence."""
from dataclasses import replace
from decimal import Decimal as D
from decimal import localcontext

import pytest

import tradeplat.paper.exchange as mod
from tests.conftest import NOW, proposal_dict
from tests.test_paper_numeric import POL, _bar, _market, _setup
from tests.test_paper_regression import ENTRY_BAR, STOP_GAP
from tradeplat.core.schemas import TradeProposal
from tradeplat.paper.exchange import LifecycleError, PaperExchange, Status
from tradeplat.paper.fills import OrderType
from tradeplat.paper.journal_meta import JournalMetaError, validate_meta
from tradeplat.paper.ledger import LedgerError
from tradeplat.paper.numeric import NumericError, NumericPolicy

LIFE = "t-00000001:entry"


def _meta(ex):
    return {e.entry_id: dict(e.meta) for e in ex.ledger.entries}


def _entry_order(ex):
    return next(o for o in ex.orders.values() if o.parent_id is None)


def _held(cfg):
    ex, order = _setup(cfg)
    ex.on_bar(_bar(0, *ENTRY_BAR))
    return ex, order


def test_deposit_carries_amount_and_the_policy_fingerprint_at_creation(cfg):
    ex = PaperExchange(cfg, D(10_000), NOW, POL)
    m = _meta(ex)["deposit:initial"]
    assert m["amount"] == "10000" and m["policy_fingerprint"] == POL.fingerprint
    ex.policy = NumericPolicy(D("1e-2"), D("1e9"), D("1e9"), D("1e12"))  # evidence immutability, not a feature
    assert _meta(ex)["deposit:initial"]["policy_fingerprint"] == POL.fingerprint


def test_every_fill_entry_validates_and_equals_the_posted_amounts(cfg):
    ex, order = _held(cfg)
    ex.on_bar(_bar(1, *STOP_GAP))
    fills = {f.fill_id: f for f in ex.fills}
    assert len(fills) >= 2
    for e in ex.ledger.entries[1:]:
        validate_meta(e.entry_id, e.meta)
        m, f = dict(e.meta), fills[e.entry_id]
        assert (m["order_id"], m["symbol"], m["side"], m["fill_id"]) == (f.order_id, f.symbol, str(f.side), f.fill_id)
        assert D(m["qty"]) == f.qty and D(m["price"]) == f.price and D(m["fee"]) == f.fee
        assert D(m["gross"]) == POL.gross(f.side, f.qty, f.price) and m["bar_key"].endswith("+00:00")
        assert m["lifecycle_id"] == LIFE and m["policy_fingerprint"] == POL.fingerprint
    sells = [dict(e.meta) for e in ex.ledger.entries if dict(e.meta).get("side") == "SELL"]
    assert sells and all("removed_cost" in m and "allocated_entry_fee" in m for m in sells)
    buys = [dict(e.meta) for e in ex.ledger.entries if dict(e.meta).get("side") == "BUY"]
    assert sum(D(m["fee"]) for m in buys) == sum(D(m["allocated_entry_fee"]) for m in sells)  # flat: pool fully used
    assert ex.reconcile() == []


def test_live_lifecycle_is_set_on_entry_kept_and_cleared_when_flat(cfg):
    ex, order = _setup(cfg)
    ex.on_bar(_bar(0, *ENTRY_BAR))
    pos = ex.positions["BTCUSDT"]
    assert pos.lifecycle_id == LIFE
    ex.on_bar(_bar(1, *STOP_GAP))
    assert pos.qty == 0 and pos.lifecycle_id == ""
    assert any(dict(e.meta).get("lifecycle_id") == LIFE and dict(e.meta)["side"] == "SELL"
               for e in ex.ledger.entries[1:])  # the final SELL still names it


def test_manual_close_carries_the_held_lifecycle(cfg):
    ex, order = _held(cfg)
    ex.close_position("BTCUSDT", _bar(1, *ENTRY_BAR).open_time, D("0.001"))
    ex.on_bar(_bar(1, *ENTRY_BAR))
    sell = [dict(e.meta) for e in ex.ledger.entries if dict(e.meta).get("side") == "SELL"][-1]
    assert sell["order_id"].startswith("close:") and sell["lifecycle_id"] == LIFE
    assert ex.positions["BTCUSDT"].lifecycle_id == "" and ex.reconcile() == []


def test_two_successive_lifecycles_do_not_leak(cfg):
    ex, _ = _held(cfg)
    ex.on_bar(_bar(1, *STOP_GAP))
    _, o2 = ex.submit_entry(TradeProposal(**proposal_dict(trade_id="t-00000002")), _market("0.001", "0.1"),
                            kind=OrderType.LIMIT, now=NOW, marks={})
    ex.on_bar(_bar(2, "100000", "100100", "99950", "100050"))
    assert ex.positions["BTCUSDT"].lifecycle_id == o2.order_id != LIFE
    assert dict(ex.ledger.entries[-1].meta)["lifecycle_id"] == o2.order_id


def test_a_fill_of_the_wrong_lifecycle_is_refused_before_posting(cfg):
    ex, order = _held(cfg)
    pos = ex.positions["BTCUSDT"]
    stop = next(o for o in ex.orders.values() if o.parent_id == LIFE and o.side.value == "SELL")
    n = len(ex.ledger.entries)
    pos.lifecycle_id = "t-00000009:entry"  # held lifecycle differs from the exit's parent
    with pytest.raises(LifecycleError):
        ex._apply(stop, stop.remaining, D("99000"), _bar(1, *STOP_GAP))
    pos.lifecycle_id = ""  # held quantity without a lifecycle
    with pytest.raises(LifecycleError):
        ex._apply(stop, stop.remaining, D("99000"), _bar(1, *STOP_GAP))
    assert len(ex.ledger.entries) == n and len(ex.fills) == 1


def test_lifecycle_error_in_a_bar_rolls_back_without_a_numeric_halt(cfg):
    ex, _ = _held(cfg)
    ex.positions["BTCUSDT"].lifecycle_id = "t-00000009:entry"
    n, fills, ids = len(ex.ledger.entries), len(ex.fills), dict(ex.ledger._by_id)
    with pytest.raises(LifecycleError):
        ex.on_bar(_bar(1, *STOP_GAP))
    assert not ex.halted and len(ex.ledger.entries) == n and len(ex.fills) == fills and ex.ledger._by_id == ids
    assert ex.positions["BTCUSDT"].lifecycle_id == "t-00000009:entry"  # restored in place to its value before the bar


def test_failure_after_the_journal_post_restores_everything_and_a_retry_posts_once(cfg, monkeypatch):
    ex, order = _setup(cfg)
    before = (len(ex.ledger.entries), len(ex.fills))
    real = mod.Fill

    def boom(*a, **k):
        raise RuntimeError("after post")
    monkeypatch.setattr(mod, "Fill", boom)
    with pytest.raises(RuntimeError):
        ex.on_bar(_bar(0, *ENTRY_BAR))
    monkeypatch.setattr(mod, "Fill", real)
    assert (len(ex.ledger.entries), len(ex.fills)) == before
    assert "BTCUSDT" not in ex.positions and ex.orders[order.order_id] is order
    ex.on_bar(_bar(0, *ENTRY_BAR))
    assert len(ex.fills) == 1 and ex.positions["BTCUSDT"].lifecycle_id == LIFE and ex.reconcile() == []


def test_malformed_evidence_rolls_back_without_a_numeric_halt(cfg, monkeypatch):
    ex, _ = _setup(cfg)

    def bad(**k):
        raise JournalMetaError("bad")
    monkeypatch.setattr(mod, "fill_meta", bad)
    with pytest.raises(JournalMetaError):
        ex.on_bar(_bar(0, *ENTRY_BAR))
    assert not ex.halted and len(ex.fills) == 0 and len(ex.ledger.entries) == 1


def test_a_genuine_numeric_overflow_still_halts(cfg):
    tiny = NumericPolicy(D("1e-8"), D("1e9"), D("100"), D("1e12"))  # the entry fill is too big
    ex, _ = _setup(cfg, tiny)
    with pytest.raises(NumericError):
        ex.on_bar(_bar(0, *ENTRY_BAR))
    assert ex.halted and len(ex.fills) == 0


def test_reconcile_detects_a_corrupted_live_lifecycle(cfg):
    ex, _ = _held(cfg)
    ex.positions["BTCUSDT"].lifecycle_id = "other"
    assert any("lifecycle" in p for p in ex.reconcile())
    ex.positions["BTCUSDT"].lifecycle_id = LIFE
    assert ex.reconcile() == []
    ex.on_bar(_bar(1, *STOP_GAP))
    ex.positions["BTCUSDT"].lifecycle_id = LIFE  # flat but not empty
    assert any("lifecycle" in p for p in ex.reconcile())


def test_evidence_does_not_depend_on_the_decimal_context(cfg):
    a, _ = _held(cfg)
    b, _ = _setup(cfg)
    with localcontext() as ctx:
        ctx.prec, ctx.rounding = 80, "ROUND_UP"
        b.on_bar(_bar(0, *ENTRY_BAR))
    assert [e.meta for e in a.ledger.entries] == [e.meta for e in b.ledger.entries]


def test_a_context_that_rounds_the_fill_arithmetic_is_refused_and_nothing_is_stored(cfg):
    """The exact ledger refuses an entry whose lines were rounded by a coarse ambient context (G4-B-B). The fill path in
    exchange.py still adds gross + fee in Decimal (G4-B-C); until then such a bar fails closed and is rolled back."""
    ex, _ = _setup(cfg)
    n = len(ex.ledger.entries)
    with localcontext() as ctx:
        ctx.prec, ctx.rounding = 3, "ROUND_UP"
        with pytest.raises(LedgerError):
            ex.on_bar(_bar(0, *ENTRY_BAR))
    assert len(ex.ledger.entries) == n and ex.fills == [] and ex.positions == {}
    assert all(o.status is Status.OPEN and o.filled_qty == 0 for o in ex.orders.values())


def test_a_further_entry_fill_of_another_order_is_refused(cfg):
    ex, order = _held(cfg)
    other = replace(order, order_id="t-00000002:entry", status=Status.OPEN, filled_qty=D(0))
    n = len(ex.ledger.entries)
    with pytest.raises(LifecycleError):
        ex._apply(other, D("0.001"), D("100000"), _bar(1, *ENTRY_BAR))
    assert len(ex.ledger.entries) == n


def test_a_failed_closing_bar_restores_the_cleared_lifecycle(cfg, monkeypatch):
    ex, _ = _held(cfg)
    pos = ex.positions["BTCUSDT"]
    real = mod.Fill

    def boom(*a, **k):
        raise RuntimeError("after post")
    monkeypatch.setattr(mod, "Fill", boom)
    with pytest.raises(RuntimeError):
        ex.on_bar(_bar(1, *STOP_GAP))
    monkeypatch.setattr(mod, "Fill", real)
    assert pos is ex.positions["BTCUSDT"] and pos.lifecycle_id == LIFE and pos.qty > 0


def test_evidence_bar_key_is_the_canonical_bar_key(cfg):
    ex, _ = _held(cfg)
    assert dict(ex.ledger.entries[-1].meta)["bar_key"] == _bar(0, *ENTRY_BAR).key
