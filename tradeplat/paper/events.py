"""Risk events: a stable identity (which occurrence) kept apart from a content fingerprint (what was recorded).

event_id    = SHA-256 of canonical JSON of the logical occurrence only (type + subject + bar where relevant). No clock,
              no violation codes, so a replay that disagrees is caught instead of stored twice.
fingerprint = SHA-256 of the whole event (UTC time as text, sorted violation codes, stage, bar).
Same id + same fingerprint is a no-op; same id + different fingerprint is a ContractError; a new id is a new event.
Hashing uses the shared canonical encoder: no built-in hash(), no Decimal arithmetic, so the ambient Decimal context
cannot change a result.
"""
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from tradeplat.core.schemas import TradeProposal
from tradeplat.strategies.canonical import sha256_hex  # pure helper; extract to core if more modules need it

EVENT_VERSION = 1


class ContractError(ValueError):
    """An event id was reused with different content."""


class EventType(StrEnum):
    SUBMISSION_REJECTED = "SUBMISSION_REJECTED"
    ENTRY_REFUSED_AT_FILL = "ENTRY_REFUSED_AT_FILL"
    STOP_GAP_LOSS = "STOP_GAP_LOSS"
    HALT_ENTRY_CANCELLED = "HALT_ENTRY_CANCELLED"
    NUMERIC_HALT = "NUMERIC_HALT"


# which parts of an event are its identity; everything else is content only
_IDENTITY = {
    EventType.SUBMISSION_REJECTED: ("trade_id",),  # the trade id is the idempotency key
    EventType.ENTRY_REFUSED_AT_FILL: ("trade_id", "bar_key"),  # order id + bar
    EventType.STOP_GAP_LOSS: ("trade_id",),  # parent entry order id = one position lifecycle, one final event
    EventType.HALT_ENTRY_CANCELLED: ("trade_id",),  # an order is cancelled once
    EventType.NUMERIC_HALT: ("bar_key",),
}


@dataclass(frozen=True)
class RiskEvent:
    trade_id: str  # the subject: a proposal id, or the order id the event is about
    at: datetime
    violations: tuple[str, ...]
    stage: str = "submission"  # "execution" = recorded while a bar was processed
    bar_key: str | None = None
    kind: EventType = EventType.SUBMISSION_REJECTED
    evidence: tuple[tuple[str, str], ...] = ()  # (name, canonical text) pairs: content only, never identity

    def __post_init__(self) -> None:
        names = [n for n, _ in self.evidence]
        if names != sorted(names) or len(set(names)) != len(names) or not all(
                isinstance(v, str) for _, v in self.evidence):
            raise ContractError("event evidence must be unique, name-sorted (name, text) pairs")
        if self.at.tzinfo is None:
            raise ContractError("an event time must carry a timezone")
        if any(getattr(self, part) is None for part in _IDENTITY[self.kind]):
            raise ContractError(f"{self.kind} needs {_IDENTITY[self.kind]}")

    @property
    def event_id(self) -> str:
        return sha256_hex({"v": EVENT_VERSION, "kind": self.kind,
                           **{p: getattr(self, p) for p in _IDENTITY[self.kind]}})

    @property
    def fingerprint(self) -> str:
        content: dict[str, Any] = {
            "v": EVENT_VERSION, "kind": self.kind, "trade_id": self.trade_id, "stage": self.stage,
            "bar_key": self.bar_key, "at": self.at.astimezone(UTC).isoformat(), "violations": sorted(self.violations)}
        if self.evidence:  # only when present, so events without evidence keep their original fingerprints
            content["evidence"] = [list(pair) for pair in self.evidence]
        return sha256_hex(content)


def record(events: list[RiskEvent], index: dict[str, str], event: RiskEvent) -> bool:
    """Append unless an identical event is already recorded. True = newly recorded."""
    known = index.get(event.event_id)
    if known is None:
        index[event.event_id] = event.fingerprint
        events.append(event)
        return True
    if known != event.fingerprint:
        raise ContractError(f"event {event.event_id} already recorded with different content")
    return False


def forget_after(events: list[RiskEvent], index: dict[str, str], keep: int) -> None:
    """Whole-bar rollback: drop events (and their ids) recorded after the first `keep`."""
    for e in events[keep:]:
        index.pop(e.event_id, None)
    del events[keep:]


def _utc_text(value: Any) -> Any:
    """Datetimes become UTC ISO text (same instant, same text in any offset); containers are walked."""
    if isinstance(value, datetime):
        if value.tzinfo is None:
            raise ContractError("a proposal time must carry a timezone")
        return value.astimezone(UTC).isoformat()
    if isinstance(value, dict):
        return {k: _utc_text(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [_utc_text(v) for v in value]
    return value


def proposal_fingerprint(p: TradeProposal) -> str:
    """Identity of exactly what the caller submitted: every field, nothing observed at submission time (no clock,
    market, portfolio or decision). Unsupported or non-finite values are refused by the shared encoder."""
    return sha256_hex({"v": EVENT_VERSION, "proposal": _utc_text(p.model_dump())})
