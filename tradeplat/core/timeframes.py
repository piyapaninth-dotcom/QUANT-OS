"""The eight supported candle timeframes and their UTC time grid (single source of truth, D-014).

All times are integer milliseconds since 1970-01-01 00:00 UTC. UTC has no daylight saving, so every timeframe has a
fixed length. Days start at 00:00 UTC. Weeks start on **Monday** 00:00 UTC; the epoch was a Thursday, so the weekly
grid is anchored at Monday 1970-01-05.
"""
from enum import StrEnum

_MINUTE = 60_000
_HOUR = 60 * _MINUTE
_DAY = 24 * _HOUR
_WEEK = 7 * _DAY
MONDAY_ANCHOR_MS = 4 * _DAY  # 1970-01-05 00:00 UTC, the first Monday after the epoch


class Timeframe(StrEnum):
    M1 = "1m"
    M5 = "5m"
    M15 = "15m"
    M30 = "30m"
    H1 = "1h"
    H4 = "4h"
    D1 = "1d"
    W1 = "1w"

    @property
    def duration_ms(self) -> int:
        return _DURATION_MS[self]

    @property
    def anchor_ms(self) -> int:
        """Where the grid starts: the epoch, except weeks, which start on a Monday."""
        return MONDAY_ANCHOR_MS if self is Timeframe.W1 else 0

    def is_aligned(self, open_time_ms: int) -> bool:
        """True if a candle of this timeframe may open at this instant."""
        return open_time_ms >= 0 and (open_time_ms - self.anchor_ms) % self.duration_ms == 0

    def floor(self, time_ms: int) -> int:
        """The opening time of the candle that contains `time_ms`.

        Only meaningful for times at or after the first candle (the epoch; for weeks, 1970-01-05). Before that the
        result is negative, which is never a valid candle: `is_aligned` says False and `latest_closed_open_ms`
        returns None. Pre-epoch data is unsupported.
        """
        return time_ms - (time_ms - self.anchor_ms) % self.duration_ms


_DURATION_MS: dict[Timeframe, int] = {
    Timeframe.M1: _MINUTE,
    Timeframe.M5: 5 * _MINUTE,
    Timeframe.M15: 15 * _MINUTE,
    Timeframe.M30: 30 * _MINUTE,
    Timeframe.H1: _HOUR,
    Timeframe.H4: 4 * _HOUR,
    Timeframe.D1: _DAY,
    Timeframe.W1: _WEEK,
}
