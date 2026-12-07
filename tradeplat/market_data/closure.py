"""When is a candle closed? (rules: docs/DECISIONS.md D-014)

Times are UTC milliseconds. "Now" always means the EXCHANGE's now, estimated from its server-time endpoint, never
the raw local clock alone. A candle that opened at `open` is closed only once

    open + duration + settle <= exchange_now

`settle` is a small safety margin so the exchange has finished adding the last trades. Anything newer is still
forming and must never be stored.

This module only *answers*; it cannot make a caller obey. The sync worker (Milestone 2.3) must treat a `None` from
`exchange_now_ms` as "store nothing this cycle".

Safety limits on the clock estimate (a garbage server time must not make a forming candle look closed):
  * a server-time request that took longer than MAX_ROUND_TRIP_MS is refused (the midpoint guess gets too loose);
  * an offset larger than MAX_OFFSET_MS in either direction is treated as implausible, so no "now" is produced;
  * an offset older than MAX_OFFSET_AGE_MS, or measured in the future of our own clock, is not trusted.
"""
from dataclasses import dataclass
from enum import StrEnum

from tradeplat.core.timeframes import Timeframe

DEFAULT_SETTLE_MS = 2_000
MAX_ROUND_TRIP_MS = 2_000  # a slower server-time request is refused
MAX_OFFSET_MS = 60_000  # |exchange clock - local clock| beyond this is implausible: no exchange time is produced
OFFSET_WARN_MS = 2_000  # beyond this the offset is usable but suspicious: the caller should log a warning
MAX_OFFSET_AGE_MS = 600_000  # a clock measurement older than 10 minutes is not trusted


class ClosureState(StrEnum):
    CLOSED = "CLOSED"
    FORMING = "FORMING"  # exists, but not finished yet
    FUTURE = "FUTURE"  # opens after the exchange's current time: impossible, so the data is wrong


class ClockMeasurementRejected(ValueError):
    """The server-time reply cannot be used to estimate the exchange clock. Treat the cycle as having no clock."""


@dataclass(frozen=True)
class ClockOffset:
    offset_ms: int  # exchange time minus local time
    measured_at_ms: int  # local time when the measurement finished

    @property
    def is_plausible(self) -> bool:
        return abs(self.offset_ms) <= MAX_OFFSET_MS

    @property
    def is_suspicious(self) -> bool:
        """Usable, but our clock and the exchange's disagree by more than expected: log a warning."""
        return abs(self.offset_ms) > OFFSET_WARN_MS


def measure_offset(server_time_ms: int, local_before_ms: int, local_after_ms: int) -> ClockOffset:
    """Compare the exchange's clock with ours, assuming the reply took equal time each way (round-trip midpoint).

    Raises ClockMeasurementRejected for a non-positive server time, a clock that went backwards during the request,
    or a request slower than MAX_ROUND_TRIP_MS.
    """
    if server_time_ms <= 0:
        raise ClockMeasurementRejected(f"server time {server_time_ms} is not a positive millisecond timestamp")
    round_trip = local_after_ms - local_before_ms
    if round_trip < 0:
        raise ClockMeasurementRejected("local clock went backwards during the measurement")
    if round_trip > MAX_ROUND_TRIP_MS:
        raise ClockMeasurementRejected(f"server-time request took {round_trip} ms (limit {MAX_ROUND_TRIP_MS} ms)")
    return ClockOffset(server_time_ms - (local_before_ms + local_after_ms) // 2, local_after_ms)


def exchange_now_ms(local_now_ms: int, offset: ClockOffset | None) -> int | None:
    """The exchange's current time, or None when we cannot trust our estimate (callers must then store nothing)."""
    if offset is None or not offset.is_plausible:
        return None
    age = local_now_ms - offset.measured_at_ms
    if age < 0 or age > MAX_OFFSET_AGE_MS:  # clock moved backwards, or measurement too old
        return None
    return local_now_ms + offset.offset_ms


def closure_state(
    open_time_ms: int, timeframe: Timeframe, now_ms: int, settle_ms: int = DEFAULT_SETTLE_MS
) -> ClosureState:
    """Closed / forming / impossible. Alignment to the time grid is checked separately (validation.py)."""
    if open_time_ms > now_ms:
        return ClosureState.FUTURE
    if open_time_ms + timeframe.duration_ms + settle_ms <= now_ms:
        return ClosureState.CLOSED
    return ClosureState.FORMING


def latest_closed_open_ms(timeframe: Timeframe, now_ms: int, settle_ms: int = DEFAULT_SETTLE_MS) -> int | None:
    """Opening time of the newest candle that is closed at `now_ms`; None if none exists yet."""
    latest = timeframe.floor(now_ms - timeframe.duration_ms - settle_ms)
    return latest if latest >= 0 else None


def next_candle_due_ms(timeframe: Timeframe, last_open_ms: int, settle_ms: int = DEFAULT_SETTLE_MS) -> int:
    """Exchange time at which the candle after `last_open_ms` becomes storable, so the worker never polls early."""
    return last_open_ms + 2 * timeframe.duration_ms + settle_ms
