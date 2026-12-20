"""Injected historical clock (M6-S1). Time in a backtest is data, never the wall clock.

Aware datetimes only (any offset is normalised to UTC; a naive one is refused, never assumed). Time moves forward or
stays; going back raises. One instance per run: no module-level state.
"""
from datetime import UTC, datetime


class ClockError(ValueError):
    """A time was naive, or tried to move the clock backwards."""


def to_utc(t: object) -> datetime:
    if not isinstance(t, datetime) or t.utcoffset() is None:
        raise ClockError("times must be timezone-aware datetimes")
    return t.astimezone(UTC)


class HistoricalClock:
    __slots__ = ("_now",)

    def __init__(self, start: datetime) -> None:
        self._now = to_utc(start)

    @property
    def now(self) -> datetime:
        return self._now

    def advance_to(self, t: datetime) -> datetime:
        t = to_utc(t)
        if t < self._now:
            raise ClockError("the clock cannot move backwards")
        self._now = t
        return t
