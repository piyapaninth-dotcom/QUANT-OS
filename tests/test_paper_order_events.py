"""OrderEvent: identity, validation and the append-only log (M5-G4-C-D1). Pure module, no exchange wiring yet."""
# ruff: noqa: E501
from datetime import UTC, datetime, timedelta, timezone

import pytest

from tradeplat.paper.events import ContractError
from tradeplat.paper.order_events import CANCEL_REASONS, OrderEvent, OrderEventLog
from tradeplat.paper.order_events import OrderEventType as T

AT = datetime(2026, 1, 1, 12, tzinfo=UTC)
def created_data(at=AT, **over):
    d = {"actor": "submission", "created_at": at.astimezone(UTC).isoformat(), "expires_at": "null",
         "initial_active_from": at.astimezone(UTC).isoformat(),
         "kind": "MARKET", "lifecycle_id": "o1", "original_qty": "1", "original_reserved_cash": "100",
         "parent_id": "null", "price": "null", "side": "BUY", "step_size": "0.001", "symbol": "BTCUSDT",
         "tick_size": "0.01"} | over
    return tuple(sorted(d.items()))


CREATED = created_data()
CANCELED = (("actor", "system"), ("cause_ref", "bar1"), ("filled_qty_at_cancel", "0"), ("reason", "halt"))


def created(oid="o1", at=AT):
    return OrderEvent(oid, T.ORDER_CREATED, 0, at, created_data(at))


def canceled(oid="o1", n=1, reason="halt"):
    return OrderEvent(oid, T.ORDER_CANCELED, n, AT, (("actor", "system"), ("cause_ref", "bar1"),
                                                      ("filled_qty_at_cancel", "0"), ("reason", reason)))


def test_fixed_vector():  # literal hex: any change to the identity rule must be deliberate
    assert created().event_id == "3599b69fdef2742788f8306c9f29750533e9004226db01979c99e217b1d286f6"


def test_identity_is_order_type_ordinal_only():
    a, b = created(), created(at=AT + timedelta(hours=1))
    assert a.event_id == b.event_id and a.fingerprint != b.fingerprint
    assert canceled().event_id != created().event_id
    assert canceled("o2").event_id != canceled().event_id
    assert canceled(n=2).event_id != canceled(n=1).event_id


def test_time_is_the_same_instant_in_any_offset():
    local = AT.astimezone(timezone(timedelta(hours=7)))
    assert created(at=local).fingerprint == created().fingerprint


@pytest.mark.parametrize("bad", [
    dict(ordinal=-1), dict(ordinal=True), dict(ordinal=1.0), dict(at=datetime(2026, 1, 1)),
    dict(data=(("b", "1"), ("a", "2"))), dict(data=(("a", "1"), ("a", "2"))), dict(data=(("a", 1),)),
    dict(data=CREATED[:-1]), dict(data=CREATED + (("zz", "x"),)),
    dict(data=created_data(lifecycle_id="")), dict(data=created_data(actor="null")), dict(data=created_data(kind="STOP")),
    dict(data=created_data(side="HOLD")), dict(data=created_data(original_qty="1.0")),
    dict(data=created_data(original_qty="abc")), dict(data=created_data(price="100.00")),
    dict(data=created_data(price="")), dict(data=created_data(parent_id="")), dict(data=created_data(created_at="x")),
    dict(data=created_data(created_at="2026-01-01T13:00:00+00:00")),  # not the event time
    dict(data=created_data(expires_at="2026-01-01T12:00:00")),  # no timezone
    dict(data=created_data(expires_at="2026-01-01T19:00:00+07:00")),  # not canonical UTC text
    dict(data=created_data(initial_active_from="")),
])
def test_malformed_events_are_refused(bad):
    args = dict(order_id="o1", kind=T.ORDER_CREATED, ordinal=0, at=AT, data=CREATED) | bad
    with pytest.raises(ContractError):
        OrderEvent(**args)


def test_a_complete_definition_with_optional_values_is_accepted():
    e = OrderEvent("o1:sl", T.ORDER_CREATED, 0, AT, created_data(
        kind="STOP_LOSS", side="SELL", parent_id="o1", price="99000", initial_active_from="null",
        expires_at="2026-01-02T00:00:00+00:00"))
    assert dict(e.data)["parent_id"] == "o1" and dict(e.data)["initial_active_from"] == "null"


def test_cancel_reason_is_a_closed_set():
    assert {"halt", "operator", "overdraw", "manual_close"} <= CANCEL_REASONS
    for r in CANCEL_REASONS:
        canceled(reason=r)
    with pytest.raises(ContractError):
        canceled(reason="because")


def test_expired_and_resized_need_their_fields():
    OrderEvent("o1", T.ORDER_EXPIRED, 1, AT, (("bar_key", "b"), ("expires_at", "x")))
    OrderEvent("o1", T.ORDER_RESIZED, 1, AT, (("new_qty", "1"), ("old_qty", "2"), ("reason", "parent_partial_cancel")))
    with pytest.raises(ContractError):
        OrderEvent("o1", T.ORDER_EXPIRED, 1, AT, (("bar_key", "b"),))
    with pytest.raises(ContractError):
        OrderEvent("o1", T.ORDER_RESIZED, 1, AT, (("new_qty", "1"), ("old_qty", "2"), ("reason", "other")))


def test_log_appends_in_order_and_is_idempotent():
    log = OrderEventLog()
    assert log.append(created()) is True
    assert log.append(created()) is False  # identical retry is a no-op
    assert log.append(canceled()) is True
    assert [e.ordinal for e in log.events] == [0, 1]
    assert log.next_ordinal("o1") == 2 and log.next_ordinal("nope") == 0


def test_log_refuses_conflict_gap_and_events_after_the_end():
    log = OrderEventLog()
    log.append(created())
    with pytest.raises(ContractError):  # same identity, different content
        log.append(created(at=AT + timedelta(hours=1)))
    with pytest.raises(ContractError):  # gap
        log.append(canceled(n=2))
    with pytest.raises(ContractError):  # order that was never created
        log.append(canceled("ghost", 1))
    with pytest.raises(ContractError):  # a second creation is a conflict, not a new order
        log.append(OrderEvent("o1", T.ORDER_CREATED, 1, AT, CREATED))
    log.append(canceled())
    with pytest.raises(ContractError):  # nothing after a terminal event
        log.append(OrderEvent("o1", T.ORDER_EXPIRED, 2, AT, (("bar_key", "b"), ("expires_at", "x"))))
    assert len(log.events) == 2  # every refusal left the log untouched


def test_truncate_restores_ids_and_counts():
    log = OrderEventLog()
    log.append(created())
    mark = len(log.events)
    log.append(canceled())
    log.truncate_to(mark)
    assert len(log.events) == 1 and log.next_ordinal("o1") == 1
    assert log.append(canceled(reason="operator")) is True  # the id is free again
