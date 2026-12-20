"""Immutable run events with deterministic identities (M6-S1).

Each event's id is SHA-256 of (kind, seq, time, previous event id, payload), so a log is a hash chain: the same inputs
give the same ids, and changing, dropping or reordering one event changes every later id. Sequence numbers come from
the log (0, 1, 2 ...), never from a clock. The log refuses time moving backwards.
"""
from dataclasses import dataclass
from datetime import datetime

from tradeplat.backtest.clock import ClockError, to_utc
from tradeplat.strategies.canonical import sha256_hex

EVENT_VERSION = 1
GENESIS_ID = sha256_hex({"v": EVENT_VERSION, "kind": "genesis"})


@dataclass(frozen=True)
class Event:
    seq: int
    at: datetime  # UTC
    prev_id: str

    def __post_init__(self) -> None:
        if self.seq < 0 or self.at != to_utc(self.at) or self.at.utcoffset() is None:
            raise ValueError("an event needs seq >= 0 and a UTC time")

    @property
    def kind(self) -> str:
        return type(self).__name__

    def payload(self) -> dict[str, str | int]:
        return {}

    @property
    def event_id(self) -> str:
        return sha256_hex({"v": EVENT_VERSION, "kind": self.kind, "seq": self.seq, "at": self.at.isoformat(),
                           "prev": self.prev_id, "data": self.payload()})


@dataclass(frozen=True)
class BarAccepted(Event):
    bar_key: str
    bar_fingerprint: str

    def payload(self) -> dict[str, str | int]:
        return {"bar_key": self.bar_key, "bar_fingerprint": self.bar_fingerprint}


@dataclass(frozen=True)
class GapObserved(Event):
    gap_id: str
    missing_intervals: int

    def payload(self) -> dict[str, str | int]:
        return {"gap_id": self.gap_id, "missing_intervals": self.missing_intervals}


class EventLog:
    def __init__(self) -> None:
        self._events: list[Event] = []

    @property
    def events(self) -> tuple[Event, ...]:
        return tuple(self._events)

    @property
    def head_id(self) -> str:
        return self._events[-1].event_id if self._events else GENESIS_ID

    def _next(self, at: datetime) -> tuple[int, datetime, str]:
        at = to_utc(at)
        if self._events and at < self._events[-1].at:
            raise ClockError("event time cannot move backwards")
        return len(self._events), at, self.head_id

    def bar_accepted(self, at: datetime, bar_key: str, bar_fingerprint: str) -> BarAccepted:
        e = BarAccepted(*self._next(at), bar_key, bar_fingerprint)
        self._events.append(e)
        return e

    def gap_observed(self, at: datetime, gap_id: str, missing_intervals: int) -> GapObserved:
        e = GapObserved(*self._next(at), gap_id, missing_intervals)
        self._events.append(e)
        return e
