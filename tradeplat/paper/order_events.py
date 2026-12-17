"""OrderEvent: the append-only record of an order's definition and lifecycle (frozen design M5-G4-C).

event_id    = SHA-256 of the canonical JSON array [order_id, type, ordinal]. No clock, no content, so a replay that
              disagrees is caught instead of stored twice. Ordinals come from the committed count of the order's events.
fingerprint = SHA-256 of the whole event (UTC time as text and the content pairs).
Same id + same fingerprint is a no-op; same id + different fingerprint is a ContractError. Pure: nothing here reads a
clock, a database or the ambient Decimal context (content values are already canonical text).
"""
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from enum import StrEnum

from tradeplat.core.decimals import canonical_text
from tradeplat.paper.events import ContractError
from tradeplat.strategies.canonical import sha256_hex

ORDER_EVENT_VERSION = 1


class OrderEventType(StrEnum):
    ORDER_CREATED = "ORDER_CREATED"
    ORDER_CANCELED = "ORDER_CANCELED"
    ORDER_EXPIRED = "ORDER_EXPIRED"
    ORDER_RESIZED = "ORDER_RESIZED"


CANCEL_REASONS = frozenset({
    "halt", "numeric_halt", "entries_blocked", "integrity_block", "refused_at_fill", "sibling_flat",
    "parent_unfilled", "overdraw", "manual_close", "operator"})

_FIELDS: dict[OrderEventType, tuple[str, ...]] = {  # the exact content names of each type, name-sorted
    OrderEventType.ORDER_CREATED: ("actor", "created_at", "expires_at", "initial_active_from", "kind", "lifecycle_id",
                                   "original_qty", "original_reserved_cash", "parent_id", "price", "side", "step_size",
                                   "symbol", "tick_size"),
    OrderEventType.ORDER_CANCELED: ("actor", "cause_ref", "filled_qty_at_cancel", "reason"),
    OrderEventType.ORDER_EXPIRED: ("bar_key", "expires_at"),
    OrderEventType.ORDER_RESIZED: ("new_qty", "old_qty", "reason"),
}
NULL = "null"  # an absent optional value is written explicitly, never left out
_KINDS = frozenset({"MARKET", "LIMIT", "STOP_LOSS", "TAKE_PROFIT"})
_TEXT = ("actor", "lifecycle_id", "symbol")  # non-empty text
_DECIMALS = ("original_qty", "original_reserved_cash", "step_size", "tick_size")  # canonical Decimal text
_TIMES = ("created_at", "expires_at", "initial_active_from")  # canonical UTC ISO text, or null where optional


def _canonical_decimal(text: str) -> bool:
    try:
        return canonical_text(Decimal(text)) == text
    except (InvalidOperation, ValueError):
        return False


def _canonical_time(text: str) -> bool:
    try:
        t = datetime.fromisoformat(text)
    except ValueError:
        return False
    return t.tzinfo is not None and t.astimezone(UTC).isoformat() == text


def _check_created(c: dict[str, str], at: datetime) -> None:
    """The immutable definition must be complete and canonical, so replay needs nothing from the live exchange."""
    if any(not c[k] or c[k] == NULL for k in _TEXT):
        raise ContractError("a creation event needs non-empty actor, lifecycle_id and symbol")
    if c["kind"] not in _KINDS or c["side"] not in ("BUY", "SELL"):
        raise ContractError("unknown order kind or side")
    if not all(_canonical_decimal(c[k]) for k in _DECIMALS):
        raise ContractError("creation decimals must be canonical text")
    if not (c["price"] == NULL or _canonical_decimal(c["price"])) or (c["parent_id"] != NULL and not c["parent_id"]):
        raise ContractError("price must be canonical or null and parent_id non-empty or null")
    if not _canonical_time(c["created_at"]) or any(
            c[k] != NULL and not _canonical_time(c[k]) for k in ("expires_at", "initial_active_from")):
        raise ContractError("creation times must be canonical UTC text (null only where optional)")
    if datetime.fromisoformat(c["created_at"]) != at:
        raise ContractError("created_at must be the event time")


_TERMINAL = (OrderEventType.ORDER_CANCELED, OrderEventType.ORDER_EXPIRED)


@dataclass(frozen=True)
class OrderEvent:
    order_id: str
    kind: OrderEventType
    ordinal: int
    at: datetime
    data: tuple[tuple[str, str], ...]  # name-sorted (name, canonical text) pairs

    def __post_init__(self) -> None:
        if not isinstance(self.ordinal, int) or isinstance(self.ordinal, bool) or self.ordinal < 0:
            raise ContractError("an order event ordinal must be a non-negative integer")
        if not isinstance(self.at, datetime) or self.at.tzinfo is None:
            raise ContractError("an order event time must carry a timezone")
        if not all(isinstance(k, str) and isinstance(v, str) for k, v in self.data):
            raise ContractError("order event content must be (text, text) pairs")
        names = tuple(n for n, _ in self.data)
        if names != _FIELDS[self.kind]:  # sorted, unique, complete and nothing extra, all at once
            raise ContractError(f"{self.kind} needs exactly {_FIELDS[self.kind]}")
        content = dict(self.data)
        if self.kind is OrderEventType.ORDER_CREATED:
            _check_created(content, self.at)
        if self.kind is OrderEventType.ORDER_CANCELED and content["reason"] not in CANCEL_REASONS:
            raise ContractError("unknown cancel reason")
        if self.kind is OrderEventType.ORDER_RESIZED and content["reason"] != "parent_partial_cancel":
            raise ContractError("unknown resize reason")

    @property
    def event_id(self) -> str:
        return sha256_hex([self.order_id, self.kind, self.ordinal])

    @property
    def fingerprint(self) -> str:
        return sha256_hex({"v": ORDER_EVENT_VERSION, "id": self.event_id, "at": self.at.astimezone(UTC).isoformat(),
                           "data": [list(p) for p in self.data]})


class OrderEventLog:
    def __init__(self) -> None:
        self.events: list[OrderEvent] = []
        self._ids: dict[str, str] = {}
        self._count: dict[str, int] = {}
        self._ended: set[str] = set()

    def __eq__(self, other: object) -> bool:  # the log is its events: equal events, equal log (state comparisons)
        return isinstance(other, OrderEventLog) and self.events == other.events

    __hash__ = None  # type: ignore[assignment]

    def next_ordinal(self, order_id: str) -> int:
        return self._count.get(order_id, 0)

    def append(self, e: OrderEvent) -> bool:
        """True = newly recorded, False = identical retry. Every refusal leaves the log untouched."""
        known = self._ids.get(e.event_id)
        if known is not None:
            if known != e.fingerprint:
                raise ContractError(f"order event {e.event_id} already recorded with different content")
            return False
        n = self.next_ordinal(e.order_id)
        if e.ordinal != n:
            raise ContractError(f"order {e.order_id}: expected ordinal {n}, got {e.ordinal}")
        if (e.kind is OrderEventType.ORDER_CREATED) != (n == 0):
            raise ContractError(f"order {e.order_id}: ORDER_CREATED must be the first and only first event")
        if e.order_id in self._ended:
            raise ContractError(f"order {e.order_id} has ended")
        self.events.append(e)
        self._ids[e.event_id] = e.fingerprint
        self._count[e.order_id] = n + 1
        if e.kind in _TERMINAL:
            self._ended.add(e.order_id)
        return True

    def truncate_to(self, keep: int) -> None:
        """Whole-bar rollback: drop events (and their ids, counts and ends) recorded after the first `keep`."""
        for e in reversed(self.events[keep:]):
            self._ids.pop(e.event_id, None)
            self._count[e.order_id] -= 1
            if not self._count[e.order_id]:
                del self._count[e.order_id]
            self._ended.discard(e.order_id)
        del self.events[keep:]
