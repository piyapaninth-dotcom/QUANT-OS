"""Pure diagnostic order replay (M5-G4-C-D3-C): hand-computed vectors, one test per diagnostic code, and a comparison
with the live exchange after every committed operation (including rollback and retry)."""
# ruff: noqa: E501, SLF001
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from fractions import Fraction as F

import pytest

from tests.conftest import NOW, proposal_dict
from tests.test_paper_execution_failures import reservations
from tests.test_paper_numeric import POL, _bar, _market, _setup
from tradeplat.core.schemas import TradeProposal
from tradeplat.paper.events import ContractError
from tradeplat.paper.exchange import Fill, PaperExchange
from tradeplat.paper.fills import OrderType, Side
from tradeplat.paper.order_events import OrderEvent
from tradeplat.paper.order_events import OrderEventType as T
from tradeplat.paper.order_replay import CODES, INCOMPLETE, ORDERING_UNPROVEN, RULE_VERSION, replay_order_state

H = timedelta(hours=1)
T0 = datetime(2026, 1, 1, tzinfo=UTC)
E, SL, TP = "t-00000001:entry", "t-00000001:sl", "t-00000001:tp"


# ---- evidence builders (synthetic, hand-computable) ------------------------------------------------------------------
def created(oid="e", at=T0, *, parent="null", kind="MARKET", side="BUY", qty="1", r0="100", step="0.1", sym="BTCUSDT",
            life="L", expires="null", active="at", price="null", actor="submission"):
    iso = at.isoformat()
    d = {"actor": actor, "created_at": iso, "expires_at": expires, "initial_active_from": iso if active == "at" else active,
         "kind": kind, "lifecycle_id": life, "original_qty": qty, "original_reserved_cash": r0, "parent_id": parent,
         "price": price, "side": side, "step_size": step, "symbol": sym, "tick_size": "0.1"}
    return OrderEvent(oid, T.ORDER_CREATED, 0, at, tuple(sorted(d.items())))


def canceled(oid="e", n=1, at=T0 + H, *, reason="operator", ref="a", filled="0", actor="ops"):
    return OrderEvent(oid, T.ORDER_CANCELED, n, at, (("actor", actor), ("cause_ref", ref), ("filled_qty_at_cancel", filled), ("reason", reason)))


def expired(oid="e", n=1, at=T0 + 2 * H, *, bar=None, expires="2026-01-01T01:00:00+00:00"):
    return OrderEvent(oid, T.ORDER_EXPIRED, n, at, (("bar_key", bar or f"BTCUSDT:1h:{(T0 + H).isoformat()}"), ("expires_at", expires)))


def resized(oid, n, at, old, new):
    return OrderEvent(oid, T.ORDER_RESIZED, n, at, (("new_qty", new), ("old_qty", old), ("reason", "parent_partial_cancel")))


def fill(oid="e", fid="f1", qty="1", at=T0 + H, side="BUY", sym="BTCUSDT"):
    return Fill(fid, oid, sym, Side(side), D(qty), D("100"), D("0.1"), at)


def codes(r):
    return sorted({d.code for d in r.diagnostics} - {ORDERING_UNPROVEN})


def run(events, fills=()):
    return replay_order_state(events, fills)


# ---- hand-computed vectors ----------------------------------------------------------------------------------------
def test_a_partly_filled_entry_with_an_armed_exit_is_reconstructed_exactly():
    # entry 1.0, reserved 100, step 0.1; 0.4 filled -> remaining 0.6, reservation 100 x 0.6 / 1.0 = 60
    r = run([created("e"), created("x", parent="e", kind="STOP_LOSS", side="SELL", active="null")], [fill("e", "f1", "0.4")])
    e, x = r.order("e"), r.order("x")
    assert (e.status, e.filled_qty, e.remaining_qty, e.reservation, e.effective_qty) == ("PARTIALLY_FILLED", F(2, 5), F(3, 5), F(60), F(1))
    assert e.terminal_reason is None and e.active_from == T0
    assert x.active_from == T0 + H and x.status == "OPEN" and x.reservation == 0  # armed by the parent's first fill
    assert codes(r) == [] and r.consistent and not r.incomplete


def test_complete_and_dust_follow_order_status_v1():
    full = run([created("e")], [fill("e", "f1", "1")]).order("e")
    assert (full.status, full.terminal_reason, full.residual_qty, full.reservation) == ("FILLED", "COMPLETE", 0, 0)
    dust = run([created("e", qty="1.05")], [fill("e", "f1", "1")]).order("e")  # remaining 0.05 < step 0.1
    assert (dust.status, dust.terminal_reason, dust.residual_qty, dust.remaining_qty) == ("FILLED", "DUST", F(1, 20), F(1, 20))
    edge = run([created("e", qty="1.1")], [fill("e", "f1", "1")]).order("e")  # remaining exactly one step: still live
    assert edge.status == "PARTIALLY_FILLED" and edge.reservation == F(100) * F(1, 10) / F(11, 10)


def test_a_cancel_resizes_nothing_by_itself_and_a_resize_changes_only_the_effective_quantity():
    ev = [created("e"), created("x", parent="e", kind="STOP_LOSS", side="SELL", active="null"),
          canceled("e", filled="0.4"), resized("x", 1, T0 + H, "1", "0.4")]
    r = run(ev, [fill("e", "f1", "0.4", at=T0 + H)])
    x = r.order("x")
    assert (x.original_qty, x.effective_qty, x.status) == (F(1), F(2, 5), "OPEN") and r.order("e").status == "CANCELED"
    assert codes(r) == []


def test_expiry_and_cancel_end_the_order_and_release_the_reservation():
    r = run([created("e", expires="2026-01-01T01:00:00+00:00"), expired("e")])
    assert (r.order("e").status, r.order("e").reservation) == ("EXPIRED", 0) and codes(r) == []
    r = run([created("e"), canceled("e")])
    assert (r.order("e").status, r.order("e").reservation) == ("CANCELED", 0)


def test_a_result_is_never_verified_and_always_says_the_ordering_is_unproven():
    r = run([created("e")])
    assert r.verified is False and r.ordering == ORDERING_UNPROVEN and r.consistent
    assert any(d.code == ORDERING_UNPROVEN for d in r.diagnostics)
    assert r.order("e").applied_event_ids == (created("e").event_id,) and r.order("nope") is None


def test_replay_is_deterministic_and_does_not_mutate_its_inputs():
    ev, fl = [created("e"), canceled("e")], [fill("e", "f1", "0.4", at=T0 + H // 2)]
    before = (list(ev), list(fl))
    assert run(ev, fl) == run(ev, fl) and (ev, fl) == before


def test_an_unsupported_rule_version_is_refused():
    with pytest.raises(ValueError):
        replay_order_state([], [], "order-status-v2")
    assert RULE_VERSION == "order-status-v1"


# ---- one test per diagnostic code ---------------------------------------------------------------------------------
@pytest.mark.parametrize("code,events,fills", [
    ("DUPLICATE_EVENT", [created("e"), created("e")], []),
    ("CONFLICTING_EVENT", [created("e"), created("e", qty="2")], []),
    ("ORDINAL_GAP", [created("e"), canceled("e", n=2)], []),
    ("UNKNOWN_ORDER", [canceled("e", n=0)], []),
    ("CREATED_NOT_FIRST", [canceled("e", n=0), created("e")], []),
    ("EVENT_AFTER_TERMINAL", [created("e"), canceled("e"), expired("e", n=2, bar=None)], []),
    ("INVALID_RESIZE", [created("e"), created("x", parent="e", kind="STOP_LOSS", side="SELL", active="null"), resized("x", 1, T0 + H, "1", "0.4")], []),  # the parent filled nothing
    ("INVALID_RESIZE", [created("e"), created("x", parent="e", kind="STOP_LOSS", side="SELL", active="null"), resized("x", 1, T0 + H, "2", "0.4")], [fill("e", "f1", "0.4", at=T0)]),  # wrong old quantity
    ("CANCEL_FILLED_MISMATCH", [created("e"), canceled("e", filled="0.3")], [fill("e", "f1", "0.4", at=T0)]),
    ("CANCEL_AFTER_FILLED", [created("e"), canceled("e")], [fill("e", "f1", "1", at=T0)]),
    ("CAUSE_UNKNOWN_FILL", [created("e"), canceled("e", reason="sibling_flat", ref="nope")], []),
    ("CAUSE_MANUAL_CLOSE_MISSING", [created("e"), canceled("e", reason="manual_close", ref="m1")], []),
    ("CAUSE_OVERDRAW_INVALID", [created("e"), canceled("e", reason="overdraw", ref="f1")], []),  # claims a fill, not an attempt
    ("CAUSE_OVERDRAW_INVALID", [created("e"), canceled("e", reason="overdraw", ref="attempt:f1")], [fill("e", "f1", "0.1", at=T0)]),  # the attempted fill exists
    ("EXPIRY_NOT_DEFINED", [created("e"), expired("e")], []),
    ("EXPIRY_MISMATCH", [created("e", expires="2026-01-01T01:00:00+00:00"), expired("e", expires="2026-01-01T02:00:00+00:00")], []),
    ("EXPIRY_TOO_EARLY", [created("e", expires="2026-01-01T05:00:00+00:00"), expired("e", expires="2026-01-01T05:00:00+00:00")], []),
    ("BAD_BAR_KEY", [created("e", expires="2026-01-01T01:00:00+00:00"), expired("e", bar="garbage")], []),
    ("FILL_UNKNOWN_ORDER", [created("e")], [fill("zz", "f1")]),
    ("DUPLICATE_FILL", [created("e")], [fill("e", "f1", "0.1"), fill("e", "f1", "0.1")]),
    ("FILL_DEFINITION_MISMATCH", [created("e")], [fill("e", "f1", "0.1", sym="ETHUSDT")]),
    ("FILL_DEFINITION_MISMATCH", [created("e")], [fill("e", "f1", "0.1", side="SELL")]),
    ("FILL_AFTER_TERMINAL", [created("e"), canceled("e", at=T0 + H)], [fill("e", "f1", "0.1", at=T0 + 2 * H)]),
    ("OVERFILL", [created("e")], [fill("e", "f1", "0.8"), fill("e", "f2", "0.8")]),
    ("OVERSELL", [created("e"), created("s", side="SELL", life="L")], [fill("e", "f1", "0.4", at=T0), fill("s", "f2", "0.6", at=T0 + H, side="SELL")]),
    ("PARENT_UNKNOWN", [created("x", parent="ghost", kind="STOP_LOSS", side="SELL", active="null")], []),
    ("LIFECYCLE_MISMATCH", [created("e"), created("x", parent="e", kind="STOP_LOSS", side="SELL", active="null", life="OTHER")], []),
    ("BAD_VALUE", [created("e", qty="0")], []),  # a zero original quantity cannot be divided into a reservation
])
def test_each_inconsistency_gets_its_fixed_code(code, events, fills):
    r = run(events, fills)
    assert code in codes(r) and code in CODES and not r.consistent
    assert r.incomplete or code not in INCOMPLETE


def test_valid_causes_are_accepted():
    ev = [created("e"), created("s", side="SELL", parent="e", active="null", kind="STOP_LOSS"),
          created("t", side="SELL", parent="e", active="null", kind="TAKE_PROFIT"),
          canceled("t", at=T0 + 2 * H, reason="sibling_flat", ref="f2"),
          created("close:BTCUSDT:m1", actor="ops", side="SELL"), created("e2", life="L2"),
          canceled("e2", reason="manual_close", ref="m1"),
          created("o", life="L3"), canceled("o", reason="overdraw", ref="attempt:o:bar")]
    r = run(ev, [fill("e", "f1", "1", at=T0), fill("s", "f2", "1", at=T0 + H, side="SELL")])
    assert [d for d in r.diagnostics if d.code.startswith("CAUSE")] == [] and codes(r) == []


def test_a_corrupted_value_in_evidence_is_a_diagnostic_and_never_an_exception():
    with pytest.raises(ContractError):  # the event itself refuses a noncanonical definition, so replay never sees one
        OrderEvent("e", T.ORDER_CREATED, 0, T0, tuple((k, "1.0" if k == "original_qty" else v) for k, v in created("e").data))
    odd = OrderEvent("e", T.ORDER_CANCELED, 1, T0, (("actor", "a"), ("cause_ref", "x"), ("filled_qty_at_cancel", "1.50"), ("reason", "operator")))
    r = run([created("e"), odd])  # a noncanonical cancel quantity: BAD_VALUE, replay still returns
    assert "BAD_VALUE" in codes(r) and r.incomplete


# ---- comparison with the live exchange after every committed operation -----------------------------------------------
def live_matches(ex):
    r = replay_order_state(ex.order_events.events, ex.fills)
    assert codes(r) == [], r.diagnostics
    assert {o.order_id for o in r.orders} == set(ex.orders)
    for o in ex.orders.values():
        p = r.order(o.order_id)
        reserve = F(o.reserved_cash) * F(o.remaining) / F(o.qty) if o.side is Side.BUY and o.status.value in ("OPEN", "PARTIALLY_FILLED") else F(0)
        assert (p.status, p.filled_qty, p.effective_qty, p.original_qty, p.remaining_qty) == (
            o.status.value, F(o.filled_qty), F(o.qty), F(o.original_qty), F(o.remaining)), o.order_id
        assert (p.terminal_reason, p.residual_qty, p.active_from, p.reservation) == (o.terminal_reason, F(o.residual_qty), o.active_from, reserve), o.order_id
    assert sum((p.reservation for p in r.orders), F(0)) == ex._reserved()
    return r


def test_replay_matches_the_live_exchange_after_every_step_of_a_full_lifecycle(cfg):
    ex = PaperExchange(cfg, D(10_000), NOW, POL)
    live_matches(ex)
    _, o = ex.submit_entry(TradeProposal(**proposal_dict()), _market("0.001", "0.1"), kind=OrderType.MARKET, now=NOW, marks={})
    live_matches(ex)
    ex.on_bar(_bar(0, "100000", "100500", "99500", "100200", v="0.04"))  # 0.004 of 0.010
    live_matches(ex)
    ex.cancel(E, action_id="a", at=NOW + H, actor="ops")  # remainder dropped, exits resized to 0.004
    live_matches(ex)
    ex.on_bar(_bar(1, "90000", "90500", "88000", "89000"))  # the stop fills, the take-profit is cancelled as a sibling
    r = live_matches(ex)
    assert ex.positions["BTCUSDT"].qty == 0 and r.order(TP).status == "CANCELED"


def test_replay_matches_through_tp_expiry_halt_close_and_blocked_bars(cfg):
    ex, _ = _setup(cfg)
    live_matches(ex)
    ex.on_bar(_bar(0, "100500", "101000", "99900", "100800"))
    live_matches(ex)
    c = ex.close_position("BTCUSDT", NOW + 2 * H, action_id="m1", actor="ops")
    live_matches(ex)
    ex.on_bar(_bar(2, "100800", "101000", "100500", "100900"))
    r = live_matches(ex)
    assert r.order(c.order_id).status == "FILLED" and r.order(SL).status == "CANCELED"

    ex2 = PaperExchange(cfg, D(10_000), NOW, POL)
    ex2.submit_entry(TradeProposal(**proposal_dict()), _market("0.001", "0.1"), kind=OrderType.LIMIT, now=NOW, marks={}, expires_at=NOW + H)
    ex2.on_bar(_bar(1, "100500", "101000", "99900", "100800"))
    assert live_matches(ex2).order(E).status == "EXPIRED"

    ex3, _ = _setup(cfg)
    ex3.halt(now=NOW + H)
    assert live_matches(ex3).order(E).status == "CANCELED"
    ex4, _ = _setup(cfg)
    ex4.halted = True
    ex4.on_bar(_bar(0, "100500", "101000", "99900", "100800"))
    assert live_matches(ex4).order(E).status == "CANCELED"


def test_replay_matches_after_a_refusal_at_fill_and_after_an_overdraw(cfg, monkeypatch):
    ex, play = reservations(cfg, "3204.60049999")
    play(ex)
    live_matches(ex)
    ex2, _ = _setup(cfg)
    monkeypatch.setattr(ex2, "_entry_violations", lambda *a: ([], D(0)))
    monkeypatch.setattr(PaperExchange, "cash", property(lambda self: D(0)))
    ex2.on_bar(_bar(0, "100500", "101000", "99900", "100800"))
    monkeypatch.undo()
    live_matches(ex2)


def test_replay_matches_after_a_rolled_back_bar_and_after_its_retry(cfg, monkeypatch):
    ex, _ = _setup(cfg)
    ex.halted = True
    b = _bar(0, "100500", "101000", "99900", "100800")

    class Refusing(dict):
        def __setitem__(self, k, v):
            raise RuntimeError
    monkeypatch.setattr(ex, "_bound_timeframe", Refusing())
    with pytest.raises(RuntimeError):
        ex.on_bar(b)
    monkeypatch.undo()
    live_matches(ex)
    ex.on_bar(b)
    live_matches(ex)
    ex.on_bar(b)  # a replay of a committed bar changes nothing
    live_matches(ex)


def test_replay_matches_after_a_failed_submission_write_and_its_retry(cfg, monkeypatch):
    ex = PaperExchange(cfg, D(10_000), NOW, POL)
    real = ex.order_events.append
    n = [0]

    def append(e):
        n[0] += 1
        if n[0] == 2:
            raise RuntimeError
        return real(e)
    monkeypatch.setattr(ex.order_events, "append", append)
    with pytest.raises(RuntimeError):
        ex.submit_entry(TradeProposal(**proposal_dict()), _market("0.001", "0.1"), kind=OrderType.LIMIT, now=NOW, marks={})
    monkeypatch.undo()
    live_matches(ex)
    ex.submit_entry(TradeProposal(**proposal_dict()), _market("0.001", "0.1"), kind=OrderType.LIMIT, now=NOW, marks={})
    live_matches(ex)


# ---- sharper checks added after mutation testing ----------------------------------------------------------------
def test_a_protective_order_is_armed_by_the_first_fill_of_its_parent_not_a_later_one():
    ev = [created("e"), created("x", parent="e", kind="STOP_LOSS", side="SELL", active="null")]
    r = run(ev, [fill("e", "f2", "0.2", at=T0 + 2 * H), fill("e", "f1", "0.2", at=T0 + H)])
    assert r.order("x").active_from == T0 + H


def test_cancelling_an_order_that_only_dust_was_left_of_is_flagged():
    r = run([created("e", qty="1.05"), canceled("e", filled="1")], [fill("e", "f1", "1", at=T0)])
    assert codes(r) == ["CANCEL_AFTER_FILLED"]


def test_a_resize_after_the_exit_already_filled_is_invalid():
    ev = [created("e"), created("x", parent="e", kind="STOP_LOSS", side="SELL", active="null"), resized("x", 1, T0 + H, "1", "0.4")]
    r = run(ev, [fill("e", "f1", "0.4", at=T0), fill("x", "f2", "0.1", at=T0, side="SELL")])
    assert "INVALID_RESIZE" in codes(r)
    ok = run(ev, [fill("e", "f1", "0.4", at=T0)])
    assert codes(ok) == []


def test_a_sibling_cause_must_be_a_fill_of_the_same_symbol():
    ev = [created("e"), created("z", sym="ETHUSDT", life="L2"), canceled("e", reason="sibling_flat", ref="f9")]
    r = run(ev, [fill("z", "f9", "0.1", sym="ETHUSDT")])
    assert "CAUSE_UNKNOWN_FILL" in codes(r)


def test_a_manual_close_cause_must_be_the_same_actors_close_order():
    ev = [created("e"), created("close:BTCUSDT:m1", actor="someone_else", side="SELL"), canceled("e", reason="manual_close", ref="m1", actor="ops")]
    assert "CAUSE_MANUAL_CLOSE_MISSING" in codes(run(ev))


def test_a_duplicated_fill_is_counted_once():
    r = run([created("e")], [fill("e", "f1", "0.1"), fill("e", "f1", "0.1")])
    assert r.order("e").filled_qty == F(1, 10) and "OVERFILL" not in codes(r) and "DUPLICATE_FILL" in codes(r)
