"""Pure diagnostic replay of order state from committed evidence (M5-G4-C-D3-C, rule version "order-status-v1").

Inputs are immutable evidence only: OrderEvents and Fills. This module never reads a PaperExchange, a live order, the
ledger, a clock or any registry, and it never raises on bad evidence: every problem is a diagnostic with a FIXED code
(never free text, never an echoed value), so a caller can compare a reconstruction with live state or refuse it.

ORDERING: the evidence has per-order ordinals but no cross-stream sequence (no journal_seq yet). Events are replayed in
the captured list order and fills are placed against events by timestamp only, so a reconstruction can be internally
consistent (`consistent`) but is NEVER `verified`; every result says ORDERING_UNPROVEN. It grants no recovery, no
resume and no trading authority.
"""
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation
from fractions import Fraction
from typing import Protocol

from tradeplat.core.decimals import canonical_text, ensure_expandable
from tradeplat.paper.order_events import NULL, OrderEvent, OrderEventType

RULE_VERSION = "order-status-v1"
ORDERING_UNPROVEN = "ORDERING_UNPROVEN"
LIVE = ("OPEN", "PARTIALLY_FILLED")

CODES = frozenset({
    ORDERING_UNPROVEN, "DUPLICATE_EVENT", "CONFLICTING_EVENT", "ORDINAL_GAP", "UNKNOWN_ORDER", "CREATED_NOT_FIRST",
    "BAD_VALUE", "EVENT_AFTER_TERMINAL", "INVALID_RESIZE", "CANCEL_FILLED_MISMATCH", "CANCEL_AFTER_FILLED",
    "CAUSE_UNKNOWN_FILL", "CAUSE_MANUAL_CLOSE_MISSING", "CAUSE_OVERDRAW_INVALID", "EXPIRY_MISMATCH",
    "EXPIRY_NOT_DEFINED", "EXPIRY_TOO_EARLY", "BAD_BAR_KEY", "FILL_UNKNOWN_ORDER", "DUPLICATE_FILL",
    "FILL_DEFINITION_MISMATCH", "FILL_AFTER_TERMINAL", "OVERFILL", "OVERSELL", "PARENT_UNKNOWN", "LIFECYCLE_MISMATCH"})
# a reconstruction that is missing evidence rather than merely contradicting it
INCOMPLETE = frozenset({"ORDINAL_GAP", "UNKNOWN_ORDER", "CREATED_NOT_FIRST", "BAD_VALUE", "PARENT_UNKNOWN",
                        "FILL_UNKNOWN_ORDER"})


class FillLike(Protocol):
    fill_id: str
    order_id: str
    symbol: str
    side: str
    qty: Decimal
    at: datetime


class Flag(Protocol):
    def __call__(self, code: str, subject: str) -> None: ...


@dataclass(frozen=True)
class Diagnostic:
    code: str
    subject: str  # an order id (or "" for the whole replay)


@dataclass(frozen=True)
class OrderProjection:
    order_id: str
    symbol: str
    side: str
    kind: str
    lifecycle_id: str
    parent_id: str | None
    original_qty: Fraction
    effective_qty: Fraction
    filled_qty: Fraction
    remaining_qty: Fraction
    status: str
    terminal_reason: str | None  # "COMPLETE" or "DUST" once FILLED
    residual_qty: Fraction
    active_from: datetime | None
    reservation: Fraction  # R0 x remaining / original_qty for a live BUY, else 0
    applied_event_ids: tuple[str, ...]


@dataclass(frozen=True)
class ReplayResult:
    orders: tuple[OrderProjection, ...]
    diagnostics: tuple[Diagnostic, ...]
    ordering: str = ORDERING_UNPROVEN
    verified: bool = False  # never True until a durable unit sequence exists

    @property
    def consistent(self) -> bool:
        return all(d.code == ORDERING_UNPROVEN for d in self.diagnostics)

    @property
    def incomplete(self) -> bool:
        return any(d.code in INCOMPLETE for d in self.diagnostics)

    def order(self, order_id: str) -> OrderProjection | None:
        return next((o for o in self.orders if o.order_id == order_id), None)


class _Bad(Exception):
    pass


def _fr(text: str) -> Fraction:
    """Canonical Decimal text -> exact Fraction, refusing anything that is not exactly the canonical form."""
    try:
        d = Decimal(text)
        if canonical_text(ensure_expandable(d)) != text:
            raise _Bad
        return Fraction(d)
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise _Bad from exc


def _fill_qty(f: FillLike) -> Fraction:
    try:
        return Fraction(ensure_expandable(f.qty))
    except (ValueError, TypeError) as exc:
        raise _Bad from exc


def replay_order_state(events: Sequence[OrderEvent], fills: Sequence[FillLike],
                       rule_version: str = RULE_VERSION) -> ReplayResult:
    if rule_version != RULE_VERSION:
        raise ValueError("unsupported rule version")
    diags: list[Diagnostic] = [Diagnostic(ORDERING_UNPROVEN, "")]

    def flag(code: str, subject: str) -> None:
        if Diagnostic(code, subject) not in diags:
            diags.append(Diagnostic(code, subject))

    # ---- events: identity, then grouping by order in captured order ----
    seen: dict[str, str] = {}
    by_order: dict[str, list[OrderEvent]] = {}
    for e in events:
        known = seen.get(e.event_id)
        if known is not None:
            flag("DUPLICATE_EVENT" if known == e.fingerprint else "CONFLICTING_EVENT", e.order_id)
            continue
        seen[e.event_id] = e.fingerprint
        by_order.setdefault(e.order_id, []).append(e)

    # ---- fills: identity and ownership ----
    fill_ids: set[str] = set()
    by_fill: dict[str, list[FillLike]] = {}
    for f in fills:
        if f.fill_id in fill_ids:
            flag("DUPLICATE_FILL", f.order_id)
            continue
        fill_ids.add(f.fill_id)
        by_fill.setdefault(f.order_id, []).append(f)
    for oid in by_fill:
        if oid not in by_order:
            flag("FILL_UNKNOWN_ORDER", oid)

    defs: dict[str, dict[str, str]] = {}
    for oid, evs in by_order.items():
        if [e.ordinal for e in evs] != list(range(len(evs))):
            flag("ORDINAL_GAP", oid)
        if evs[0].kind is not OrderEventType.ORDER_CREATED or any(
                e.kind is OrderEventType.ORDER_CREATED for e in evs[1:]):
            flag("CREATED_NOT_FIRST" if any(e.kind is OrderEventType.ORDER_CREATED for e in evs) else "UNKNOWN_ORDER",
                 oid)
            continue
        defs[oid] = dict(evs[0].data)

    def owned(oid: str) -> list[FillLike]:  # fills that agree with the definition; the others are flagged and ignored
        d, good = defs[oid], []
        for f in by_fill.get(oid, []):
            if f.symbol != d["symbol"] or str(f.side) != d["side"]:
                flag("FILL_DEFINITION_MISMATCH", oid)
            else:
                good.append(f)
        return good

    def filled_until(fs: list[FillLike], t: datetime | None) -> Fraction:
        return sum((_fill_qty(f) for f in fs if t is None or f.at <= t), Fraction(0))

    projections: list[OrderProjection] = []
    fills_of: dict[str, list[FillLike]] = {}
    for oid in defs:
        fills_of[oid] = owned(oid)

    for oid, d in defs.items():
        try:
            original, r0, step = _fr(d["original_qty"]), _fr(d["original_reserved_cash"]), _fr(d["step_size"])
            if original <= 0 or step <= 0:
                raise _Bad
            effective = original
            my_fills = fills_of[oid]
            parent = d["parent_id"] if d["parent_id"] != NULL else None
            if parent is not None:
                if parent not in defs:
                    flag("PARENT_UNKNOWN", oid)
                elif defs[parent]["lifecycle_id"] != d["lifecycle_id"]:
                    flag("LIFECYCLE_MISMATCH", oid)
            terminal: tuple[str, datetime] | None = None
            applied: list[str] = []
            for e in by_order[oid]:
                applied.append(e.event_id)
                c = dict(e.data)
                if terminal is not None and e.kind is not OrderEventType.ORDER_CREATED:
                    flag("EVENT_AFTER_TERMINAL", oid)
                    continue
                if e.kind is OrderEventType.ORDER_RESIZED:
                    old, new = _fr(c["old_qty"]), _fr(c["new_qty"])
                    parent_filled = (filled_until(fills_of.get(parent, []), e.at) if parent in defs else None)
                    if (old != effective or not 0 <= new < old or parent_filled is None or new != parent_filled
                            or filled_until(my_fills, e.at) != 0):
                        flag("INVALID_RESIZE", oid)
                    effective = new
                elif e.kind is OrderEventType.ORDER_CANCELED:
                    if _fr(c["filled_qty_at_cancel"]) != filled_until(my_fills, e.at):
                        flag("CANCEL_FILLED_MISMATCH", oid)
                    done = filled_until(my_fills, e.at)
                    if effective - done <= 0 or effective - done < step:
                        flag("CANCEL_AFTER_FILLED", oid)
                    _check_cause(c, d, oid, fill_ids, defs, by_fill, flag)
                    terminal = ("CANCELED", e.at)
                elif e.kind is OrderEventType.ORDER_EXPIRED:
                    _check_expiry(c, d, oid, flag)
                    terminal = ("EXPIRED", e.at)
            total = filled_until(my_fills, None)
            if total > effective:
                flag("OVERFILL", oid)
            if terminal is not None and any(f.at > terminal[1] for f in my_fills):
                flag("FILL_AFTER_TERMINAL", oid)
            remaining = effective - total
            if terminal is not None:
                status, reason, residual = terminal[0], None, Fraction(0)
            elif remaining <= 0 or remaining < step:
                status = "FILLED"
                reason, residual = ("COMPLETE", Fraction(0)) if remaining <= 0 else ("DUST", remaining)
            else:
                status, reason, residual = ("PARTIALLY_FILLED" if total > 0 else "OPEN"), None, Fraction(0)
            if d["initial_active_from"] != NULL:
                active: datetime | None = datetime.fromisoformat(d["initial_active_from"])
            else:  # a protective order is armed by the first fill of its parent entry
                firsts = sorted(f.at for f in fills_of.get(parent or "", []))
                active = firsts[0] if firsts else None
            live_buy = d["side"] == "BUY" and status in LIVE
            projections.append(OrderProjection(
                oid, d["symbol"], d["side"], d["kind"], d["lifecycle_id"], parent, original, effective, total,
                remaining, status, reason, residual, active, r0 * remaining / original if live_buy else Fraction(0),
                tuple(applied)))
        except (_Bad, KeyError, ZeroDivisionError, ValueError):
            flag("BAD_VALUE", oid)

    # a symbol can never be sold below zero, whichever order the sells came from
    pos: dict[str, Fraction] = {}
    allf = sorted((f for oid in defs for f in fills_of[oid]), key=lambda f: f.at)
    for f in allf:
        try:
            pos[f.symbol] = pos.get(f.symbol, Fraction(0)) + (_fill_qty(f) if str(f.side) == "BUY" else -_fill_qty(f))
        except _Bad:
            flag("BAD_VALUE", f.order_id)
            continue
        if pos[f.symbol] < 0:
            flag("OVERSELL", f.order_id)

    return ReplayResult(tuple(projections), tuple(diags))


def _check_expiry(c: dict[str, str], d: dict[str, str], oid: str, flag: Flag) -> None:
    if d["expires_at"] == NULL:
        flag("EXPIRY_NOT_DEFINED", oid)
        return
    if c["expires_at"] != d["expires_at"]:
        flag("EXPIRY_MISMATCH", oid)
    try:  # bar key = symbol:timeframe:open_time(ISO, itself containing colons)
        opened = datetime.fromisoformat(c["bar_key"].split(":", 2)[2])
    except (IndexError, ValueError):
        flag("BAD_BAR_KEY", oid)
        return
    if opened < datetime.fromisoformat(d["expires_at"]):
        flag("EXPIRY_TOO_EARLY", oid)


def _check_cause(c: dict[str, str], d: dict[str, str], oid: str, fill_ids: set[str], defs: dict[str, dict[str, str]],
                 by_fill: dict[str, list[FillLike]], flag: Flag) -> None:
    reason, ref = c["reason"], c["cause_ref"]
    if reason == "sibling_flat":
        owner = next((f for fs in by_fill.values() for f in fs if f.fill_id == ref), None)
        if owner is None or owner.symbol != d["symbol"]:
            flag("CAUSE_UNKNOWN_FILL", oid)
    elif reason == "manual_close":
        close = defs.get(f"close:{d['symbol']}:{ref}")
        if close is None or close["actor"] != c["actor"]:
            flag("CAUSE_MANUAL_CLOSE_MISSING", oid)
    elif reason == "overdraw":
        if not ref.startswith("attempt:") or ref.removeprefix("attempt:") in fill_ids:
            flag("CAUSE_OVERDRAW_INVALID", oid)
