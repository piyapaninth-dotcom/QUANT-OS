"""OrderEvents emitted by the exchange (M5-G4-C-D2): creation, cancel, resize, expiry, halt, manual close, refusal at
fill, overdraw and sibling cancel, each inside the same transaction as the state change it describes."""
# ruff: noqa: SLF001, E501
from datetime import timedelta
from decimal import Decimal as D

import pytest

import tradeplat.paper.exchange as exm
from tests.conftest import NOW, proposal_dict
from tests.test_paper_execution_failures import reservations
from tests.test_paper_numeric import POL, _bar, _market, _setup
from tradeplat.core.decimals import canonical_text
from tradeplat.core.schemas import TradeProposal
from tradeplat.paper.exchange import PaperExchange, Status
from tradeplat.paper.fills import OrderType
from tradeplat.paper.order_events import OrderEventLog
from tradeplat.paper.order_events import OrderEventType as T

H = timedelta(hours=1)
E, SL, TP = "t-00000001:entry", "t-00000001:sl", "t-00000001:tp"


def trail(ex, oid):
    return [(e.kind.value.removeprefix("ORDER_"), dict(e.data)) for e in ex.order_events.events if e.order_id == oid]


def kinds(ex, oid):
    return [k for k, _ in trail(ex, oid)]


def reasons(ex, oid):
    return [d["reason"] for k, d in trail(ex, oid) if k == "CANCELED"]


def consistent(ex):
    """Every order has its creation first, and its status agrees with its events (derived, never stored twice)."""
    for oid, o in ex.orders.items():
        ks = kinds(ex, oid)
        assert ks and ks[0] == "CREATED" and ks.count("CREATED") == 1, oid
        assert (o.status is Status.CANCELED) == ("CANCELED" in ks), oid
        assert (o.status is Status.EXPIRED) == ("EXPIRED" in ks), oid
        assert ks.count("CANCELED") + ks.count("EXPIRED") <= 1, oid
    assert {e.order_id for e in ex.order_events.events} == set(ex.orders)


def state(ex):
    return ({k: dict(vars(o)) for k, o in ex.orders.items()}, list(ex.order_events.events), list(ex.risk_events),
            dict(ex._event_ids), ex.halted, ex._peak, dict(ex._submissions), set(ex._seen_trades))


def partial(cfg):
    """MARKET entry for 0.010 of which only 0.004 fills (10% of a 0.04 bar)."""
    ex = PaperExchange(cfg, D(10_000), NOW, POL)
    _, o = ex.submit_entry(TradeProposal(**proposal_dict()), _market("0.001", "0.1"), kind=OrderType.MARKET, now=NOW,
                           marks={})
    ex.on_bar(_bar(0, "100000", "100500", "99500", "100200", v="0.04"))
    assert o.filled_qty == D("0.004")
    return ex, o


class Boom(RuntimeError):
    pass


def fail_on_append(monkeypatch, ex, nth):
    real, n = ex.order_events.append, [0]

    def append(e):
        n[0] += 1
        if n[0] == nth:
            raise Boom
        return real(e)
    monkeypatch.setattr(ex.order_events, "append", append)


# ---- creation ----------------------------------------------------------------------------------------------------
def test_an_accepted_submission_creates_three_orders_with_their_complete_definition(cfg):
    ex, o = _setup(cfg)
    assert [e.order_id for e in ex.order_events.events] == [E, SL, TP]
    t0 = NOW.isoformat()
    base = {"actor": "submission", "created_at": t0, "expires_at": "null", "lifecycle_id": E, "step_size": "0.001",
            "symbol": "BTCUSDT", "tick_size": "0.1", "original_qty": "0.01"}
    assert dict(ex.order_events.events[0].data) == base | {
        "initial_active_from": t0, "kind": "LIMIT", "original_reserved_cash": "1001.5", "parent_id": "null",
        "price": "100000", "side": "BUY"}
    assert dict(ex.order_events.events[1].data) == base | {
        "initial_active_from": "null", "kind": "STOP_LOSS", "original_reserved_cash": "0", "parent_id": E,
        "price": "99000", "side": "SELL"}
    assert dict(ex.order_events.events[2].data) == base | {
        "initial_active_from": "null", "kind": "TAKE_PROFIT", "original_reserved_cash": "0", "parent_id": E,
        "price": "103000", "side": "SELL"}
    consistent(ex)


def test_a_market_entry_with_an_expiry_records_a_null_price_and_the_expiry(cfg):
    ex = PaperExchange(cfg, D(10_000), NOW, POL)
    ex.submit_entry(TradeProposal(**proposal_dict()), _market("0.001", "0.1"), kind=OrderType.MARKET, now=NOW,
                    marks={}, expires_at=NOW + H)
    d = dict(ex.order_events.events[0].data)
    assert d["price"] == "null" and d["expires_at"] == (NOW + H).isoformat() and d["kind"] == "MARKET"


def test_every_created_event_matches_its_live_order_and_links_to_an_existing_parent(cfg):
    ex, _ = _setup(cfg)
    ex.on_bar(_bar(0, "100500", "101000", "99900", "100800"))
    c = ex.close_position("BTCUSDT", NOW + 2 * H, action_id="m1", actor="ops")
    for e in ex.order_events.events:
        if e.kind is not T.ORDER_CREATED:
            continue
        d, o = dict(e.data), ex.orders[e.order_id]
        assert d["parent_id"] == (o.parent_id or "null") and d["lifecycle_id"] == E
        assert d["original_qty"] == canonical_text(o.original_qty)
        assert d["parent_id"] == "null" or d["parent_id"] in ex.orders
        assert d["kind"] == o.kind.value and d["side"] == o.side.value
    assert dict(ex.order_events.events[-1].data)["actor"] == "ops" and c.order_id == ex.order_events.events[-1].order_id


def test_a_rejected_submission_creates_no_order_event(cfg):
    ex = PaperExchange(cfg, D(10_000), NOW, POL)
    d, o = ex.submit_entry(TradeProposal(**proposal_dict(proposed_position_size="5")), _market("0.001", "0.1"),
                           kind=OrderType.LIMIT, now=NOW, marks={})
    assert not d.approved and o is None and ex.order_events.events == []


def test_a_retry_of_a_submission_adds_nothing(cfg):
    ex, _ = _setup(cfg)
    n = len(ex.order_events.events)
    ex.submit_entry(TradeProposal(**proposal_dict()), _market("0.001", "0.1"), kind=OrderType.LIMIT, now=NOW, marks={})
    assert len(ex.order_events.events) == n == 3


@pytest.mark.parametrize("nth", [1, 2, 3])
def test_a_failed_event_write_during_submission_leaves_nothing_and_a_retry_works(cfg, monkeypatch, nth):
    ex = PaperExchange(cfg, D(10_000), NOW, POL)
    before = state(ex)
    fail_on_append(monkeypatch, ex, nth)
    with pytest.raises(Boom):
        ex.submit_entry(TradeProposal(**proposal_dict()), _market("0.001", "0.1"), kind=OrderType.LIMIT, now=NOW,
                        marks={})
    monkeypatch.undo()
    assert state(ex) == before and ex.order_events.events == []
    ex.submit_entry(TradeProposal(**proposal_dict()), _market("0.001", "0.1"), kind=OrderType.LIMIT, now=NOW, marks={})
    assert len(ex.order_events.events) == 3
    consistent(ex)


# ---- cancel and resize -------------------------------------------------------------------------------------------
def test_cancelling_an_unfilled_entry_cancels_its_exits_with_their_own_events(cfg):
    ex, o = _setup(cfg)
    ex.cancel(E, action_id="ticket-1", at=NOW + H, actor="ops")
    assert [trail(ex, x)[1][1]["cause_ref"] for x in (SL, TP)] == ["ticket-1", "ticket-1"]
    assert trail(ex, E)[1] == ("CANCELED", {"actor": "ops", "cause_ref": "ticket-1", "filled_qty_at_cancel": "0", "reason": "operator"})
    assert reasons(ex, SL) == reasons(ex, TP) == ["parent_unfilled"]
    assert all(e.at == NOW + H for e in ex.order_events.events[3:])
    consistent(ex)
    n = len(ex.order_events.events)
    ex.cancel(E, action_id="again", at=NOW + 2 * H, actor="ops")  # cancelling again changes nothing and records nothing
    assert len(ex.order_events.events) == n


def test_cancelling_a_partly_filled_entry_resizes_the_exits_once(cfg):
    ex, o = partial(cfg)
    ex.cancel(E, action_id="x", at=NOW + H, actor="ops")
    assert trail(ex, E)[-1][1]["filled_qty_at_cancel"] == "0.004"
    assert trail(ex, SL)[1] == ("RESIZED", {"new_qty": "0.004", "old_qty": "0.01", "reason": "parent_partial_cancel"})
    assert ex.orders[SL].qty == D("0.004") and ex.orders[SL].status is Status.OPEN
    n = len(ex.order_events.events)
    ex.cancel(E, action_id="again", at=NOW + 2 * H, actor="ops")
    assert len(ex.order_events.events) == n  # the second cancel has nothing left to resize
    assert trail(ex, SL)[0][1]["original_qty"] == "0.01"  # the definition is never rewritten
    consistent(ex)


@pytest.mark.parametrize("nth", [1, 2, 3])
def test_a_failed_event_write_during_cancel_restores_orders_and_events(cfg, monkeypatch, nth):
    ex, _ = _setup(cfg)
    before = state(ex)
    fail_on_append(monkeypatch, ex, nth)
    with pytest.raises(Boom):
        ex.cancel(E, action_id="a1", at=NOW + H, actor="ops")
    monkeypatch.undo()
    assert state(ex) == before
    ex.cancel(E, action_id="a1", at=NOW + H, actor="ops")
    assert len(ex.order_events.events) == 6
    consistent(ex)


def test_a_failed_resize_write_restores_the_partial_entry(cfg, monkeypatch):
    ex, _ = partial(cfg)
    before = state(ex)
    fail_on_append(monkeypatch, ex, 2)  # the cancel is written, the first resize is not
    with pytest.raises(Boom):
        ex.cancel(E, action_id="a1", at=NOW + H, actor="ops")
    monkeypatch.undo()
    assert state(ex) == before and ex.orders[SL].qty == D("0.01")


# ---- expiry ------------------------------------------------------------------------------------------------------
def test_expiry_of_an_unfilled_entry_cancels_its_exits(cfg):
    ex = PaperExchange(cfg, D(10_000), NOW, POL)
    ex.submit_entry(TradeProposal(**proposal_dict()), _market("0.001", "0.1"), kind=OrderType.LIMIT, now=NOW, marks={},
                    expires_at=NOW + H)
    b = _bar(1, "100500", "101000", "99900", "100800")
    ex.on_bar(b)
    [(k, d)] = [x for x in trail(ex, E) if x[0] == "EXPIRED"]
    assert d == {"bar_key": b.key, "expires_at": (NOW + H).isoformat()}
    assert reasons(ex, SL) == reasons(ex, TP) == ["parent_unfilled"]
    consistent(ex)


def test_expiry_of_a_partly_filled_entry_keeps_and_does_not_resize_its_exits(cfg):
    ex = PaperExchange(cfg, D(10_000), NOW, POL)
    ex.submit_entry(TradeProposal(**proposal_dict()), _market("0.001", "0.1"), kind=OrderType.MARKET, now=NOW,
                    marks={}, expires_at=NOW + H)
    ex.on_bar(_bar(0, "100000", "100500", "99500", "100200", v="0.04"))
    ex.on_bar(_bar(1, "100200", "100500", "99500", "100200", v="0.04"))
    assert kinds(ex, E)[-1] == "EXPIRED" and kinds(ex, SL) == ["CREATED"] and ex.orders[SL].qty == D("0.01")
    consistent(ex)


# ---- halt --------------------------------------------------------------------------------------------------------
def test_direct_halt_records_order_cancels_next_to_the_risk_event(cfg):
    ex, _ = _setup(cfg)
    ex.halt(now=NOW + H)
    assert trail(ex, E)[1][1] == {"actor": "system", "cause_ref": f"halt@{(NOW + H).isoformat()}", "filled_qty_at_cancel": "0", "reason": "halt"}
    assert reasons(ex, SL) == ["parent_unfilled"] and len(ex.risk_events) == 1
    consistent(ex)


def test_a_failed_direct_halt_leaves_no_order_event(cfg, monkeypatch):
    ex, _ = _setup(cfg)
    before = state(ex)
    fail_on_append(monkeypatch, ex, 2)
    with pytest.raises(Boom):
        ex.halt(now=NOW + H)
    monkeypatch.undo()
    assert state(ex) == before and not ex.halted


def test_bar_start_cancellation_is_an_entries_blocked_cancel_with_the_bar_as_cause(cfg):
    ex, _ = _setup(cfg)
    ex.halted = True
    b = _bar(0, "100500", "101000", "99900", "100800")
    ex.on_bar(b)
    assert trail(ex, E)[1][1] == {"actor": "system", "cause_ref": b.key, "filled_qty_at_cancel": "0", "reason": "entries_blocked"}
    consistent(ex)


def test_a_failed_bar_rolls_its_order_events_back_and_the_retry_writes_them_once(cfg, monkeypatch):
    ex, _ = _setup(cfg)
    ex.halted = True
    b = _bar(0, "100500", "101000", "99900", "100800")
    before = state(ex)

    class Refusing(dict):
        def __setitem__(self, k, v):
            raise Boom
    monkeypatch.setattr(ex, "_bound_timeframe", Refusing())
    with pytest.raises(Boom):
        ex.on_bar(b)
    monkeypatch.undo()
    assert state(ex) == before and len(ex.order_events.events) == 3
    ex.on_bar(b)
    assert len(ex.order_events.events) == 6
    consistent(ex)


# ---- inside a bar ------------------------------------------------------------------------------------------------
def test_a_stop_fill_cancels_the_sibling_exit_as_sibling_flat(cfg):
    ex, _ = _setup(cfg)
    ex.on_bar(_bar(0, "100500", "101000", "99900", "100800"))  # the entry fills and arms the exits
    ex.on_bar(_bar(1, "90000", "90500", "88000", "89000"))  # the stop fills
    assert kinds(ex, SL) == ["CREATED"] and ex.orders[SL].status is Status.FILLED
    [(k, d)] = [x for x in trail(ex, TP) if x[0] == "CANCELED"]
    assert d["reason"] == "sibling_flat" and d["cause_ref"] == f"{SL}:{_bar(1, '1', '1', '1', '1').key}"
    consistent(ex)


def test_a_refusal_at_fill_cancels_the_entry_with_the_bar_as_cause(cfg):
    ex, play = reservations(cfg, "3204.60049999")
    play(ex)
    [(k, d)] = [x for x in trail(ex, E) if x[0] == "CANCELED"]
    assert d["reason"] == "refused_at_fill" and d["filled_qty_at_cancel"] == "0"
    risk = [e for e in ex.risk_events if e.kind.value == "ENTRY_REFUSED_AT_FILL"]  # the cause names a real RiskEvent
    assert [(e.trade_id, e.bar_key) for e in risk] == [(E, d["cause_ref"])]
    assert reasons(ex, f"{E.split(':')[0]}:sl") == ["parent_unfilled"]
    consistent(ex)


def test_an_overdraw_cancels_the_entry_and_its_exits(cfg, monkeypatch):
    ex, _ = _setup(cfg)
    monkeypatch.setattr(ex, "_entry_violations", lambda *a: ([], D(0)))  # the fill-time check is not the subject here
    monkeypatch.setattr(PaperExchange, "cash", property(lambda self: D(0)))
    ex.on_bar(_bar(0, "100500", "101000", "99900", "100800"))
    monkeypatch.undo()
    assert reasons(ex, E) == ["overdraw"] and reasons(ex, SL) == ["overdraw"] and not ex.fills
    refs = {d["cause_ref"] for e in ex.order_events.events if e.kind is T.ORDER_CANCELED for d in [dict(e.data)]}
    assert refs == {f"attempt:{E}:{_bar(0, '1', '1', '1', '1').key}"}  # an attempt, never a claimed fill
    consistent(ex)


# ---- manual close ------------------------------------------------------------------------------------------------
def test_close_position_cancels_live_orders_and_creates_the_close_order(cfg):
    ex, _ = _setup(cfg)
    ex.on_bar(_bar(0, "100500", "101000", "99900", "100800"))
    c = ex.close_position("BTCUSDT", NOW + 2 * H, action_id="m1", actor="ops")
    assert reasons(ex, SL) == reasons(ex, TP) == ["manual_close"]
    assert trail(ex, SL)[1][1]["actor"] == "ops" and trail(ex, TP)[1][1]["actor"] == "ops"
    assert trail(ex, SL)[1][1]["cause_ref"] == "m1" and c.order_id == "close:BTCUSDT:m1" and kinds(ex, c.order_id) == ["CREATED"]
    n = len(ex.order_events.events)
    assert ex.close_position("BTCUSDT", NOW + 3 * H, action_id="m2", actor="ops") is c
    assert len(ex.order_events.events) == n
    consistent(ex)


@pytest.mark.parametrize("nth", [1, 2, 3])
def test_a_failed_close_leaves_everything_as_it_was(cfg, monkeypatch, nth):
    ex, _ = _setup(cfg)
    ex.on_bar(_bar(0, "100500", "101000", "99900", "100800"))
    before = state(ex)
    fail_on_append(monkeypatch, ex, nth)
    with pytest.raises(Boom):
        ex.close_position("BTCUSDT", NOW + 2 * H, action_id="m1", actor="ops")
    monkeypatch.undo()
    assert state(ex) == before and len(ex.orders) == 3
    ex.close_position("BTCUSDT", NOW + 2 * H, action_id="m1", actor="ops")
    assert len(ex.order_events.events) == 6
    consistent(ex)


# ---- the whole lifecycle -----------------------------------------------------------------------------------------
def test_events_do_not_change_trading_and_a_full_lifecycle_is_consistent(cfg):
    ex, _ = _setup(cfg)
    ex.on_bar(_bar(0, "100500", "101000", "99900", "100800"))
    ex.on_bar(_bar(1, "103500", "104000", "103100", "103800"))  # the take-profit fills
    assert ex.positions["BTCUSDT"].qty == 0 and ex.reconcile() == []
    assert reasons(ex, SL) == ["sibling_flat"] and kinds(ex, E) == ["CREATED"]
    consistent(ex)
    assert isinstance(ex.order_events, OrderEventLog) and T.ORDER_CREATED in {e.kind for e in ex.order_events.events}
    assert exm.PaperExchange is PaperExchange


# ---- contract alignment (D2-C) ----------------------------------------------------------------------------------
def test_a_public_cancel_needs_an_action_id_a_time_and_an_actor_and_changes_nothing_without_them(cfg):
    ex, _ = _setup(cfg)
    before = state(ex)
    with pytest.raises(TypeError):
        ex.cancel(E)  # type: ignore[call-arg]
    with pytest.raises(TypeError):
        ex.cancel(E, action_id="a", actor="ops")  # type: ignore[call-arg]  # no implicit time
    for bad in (dict(action_id="", at=NOW, actor="ops"), dict(action_id="a", at=NOW, actor=""),
                dict(action_id="a", at=NOW.replace(tzinfo=None), actor="ops")):
        with pytest.raises(ValueError, match="non-empty|timezone-aware"):
            ex.cancel(E, **bad)
    assert state(ex) == before


def test_the_actor_is_recorded_on_every_event_of_the_action(cfg):
    ex, _ = _setup(cfg)
    ex.cancel(E, action_id="a", at=NOW + H, actor="ops")
    assert {dict(e.data)["actor"] for e in ex.order_events.events[3:]} == {"ops"}


def test_close_position_takes_its_rules_from_the_held_entry_and_has_a_deterministic_identity(cfg):
    ex, entry = _setup(cfg)
    ex.on_bar(_bar(0, "100500", "101000", "99900", "100800"))
    ex._rules["BTCUSDT"] = (D("1"), D("1"))  # a later submission may overwrite the registry: history must not follow
    c = ex.close_position("BTCUSDT", NOW + 2 * H, action_id="m1", actor="ops")
    assert (c.step_size, c.tick_size) == (entry.step_size, entry.tick_size) == (D("0.001"), D("0.1"))
    assert c.order_id == "close:BTCUSDT:m1" and trail(ex, c.order_id)[0][1]["actor"] == "ops"
    with pytest.raises(TypeError):
        ex.close_position("BTCUSDT", NOW, D("0.001"), action_id="m9", actor="ops")  # type: ignore[call-arg,misc]


def test_a_close_action_retried_after_it_filled_returns_the_same_order(cfg):
    ex, _ = _setup(cfg)
    ex.on_bar(_bar(0, "100500", "101000", "99900", "100800"))
    c = ex.close_position("BTCUSDT", NOW + 2 * H, action_id="m1", actor="ops")
    ex.on_bar(_bar(2, "100800", "101000", "100500", "100900"))
    assert c.status is Status.FILLED and ex.positions["BTCUSDT"].qty == 0
    n = len(ex.order_events.events)
    assert ex.close_position("BTCUSDT", NOW + 3 * H, action_id="m1", actor="ops") is c
    assert len(ex.order_events.events) == n


def test_close_refuses_missing_identity_and_a_position_with_no_entry_order(cfg):
    ex, _ = _setup(cfg)
    ex.on_bar(_bar(0, "100500", "101000", "99900", "100800"))
    before = state(ex)
    with pytest.raises(ValueError):
        ex.close_position("BTCUSDT", NOW + 2 * H, action_id="", actor="ops")
    ex.positions["BTCUSDT"].lifecycle_id = "ghost"
    with pytest.raises(ValueError, match="entry order"):
        ex.close_position("BTCUSDT", NOW + 2 * H, action_id="m1", actor="ops")
    ex.positions["BTCUSDT"].lifecycle_id = E
    assert state(ex) == before


def test_original_qty_is_immutable_while_the_effective_qty_follows_resizes(cfg):
    ex, _ = partial(cfg)
    ex.cancel(E, action_id="a", at=NOW + H, actor="ops")
    sl = ex.orders[SL]
    assert (sl.original_qty, sl.effective_qty, sl.qty) == (D("0.01"), D("0.004"), D("0.004"))
    with pytest.raises(AttributeError):
        sl.original_qty = D("0.004")
    assert trail(ex, SL)[0][1]["original_qty"] == "0.01"


def test_terminal_reason_is_complete_for_a_full_fill_and_dust_below_one_step(cfg):
    ex, o = _setup(cfg)
    ex.on_bar(_bar(0, "100500", "101000", "99900", "100800"))
    assert (o.status, o.terminal_reason, o.residual_qty) == (Status.FILLED, "COMPLETE", D(0))
    ex2, o2 = _setup(cfg)
    o2.qty = D("0.0105")  # not a multiple of the step: no valid submission makes this, so it is injected
    ex2.on_bar(_bar(0, "100500", "101000", "99900", "100800"))
    assert (o2.status, o2.filled_qty, o2.terminal_reason, o2.residual_qty) == (
        Status.FILLED, D("0.010"), "DUST", D("0.0005"))
    assert o2.original_qty == D("0.01")  # the definition was taken before the injection
    o3 = _setup(cfg)[1]
    assert (o3.status, o3.terminal_reason, o3.residual_qty) == (Status.OPEN, None, D(0))


def test_the_exchange_binds_its_risk_configuration_and_every_submission_records_it(cfg):
    ex, _ = _setup(cfg)
    assert ex._risk_config_sha256 == cfg.sha256 != ""
    assert ex._submissions["t-00000001"].risk_config_sha256 == cfg.sha256
    ex.cfg = cfg.__class__(**{**cfg.__dict__, "sha256": "f" * 64})
    before = state(ex)
    with pytest.raises(ValueError, match="risk configuration"):
        ex.submit_entry(TradeProposal(**proposal_dict(trade_id="t-00000002")), _market("0.001", "0.1"),
                        kind=OrderType.LIMIT, now=NOW, marks={})
    assert state(ex) == before
