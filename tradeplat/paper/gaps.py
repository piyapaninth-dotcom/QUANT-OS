"""Missing-bar gaps (M5-G2-D): a data-quality observation, never a trading rule.

A gap is reported when a newer committed bar opens later than the previous committed bar's open plus one timeframe
length. Exact integer arithmetic on microseconds, no calendar, no tolerance. The exact timestamps are authoritative;
`missing_intervals` and `aligned_to_stream` are diagnostics only and never refuse a bar.

gap_id      = SHA-256 of (version, symbol, timeframe, first missing open): one gap per stream and missing opening.
fingerprint = SHA-256 of every field, so a same-id record with other content is detected, not overwritten.
No wall-clock time is stored: the revealing bar is the deterministic observation point.
"""
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from tradeplat.strategies.canonical import sha256_hex  # pure helper; extract to core if more modules need it

GAP_IDENTITY_VERSION = 1
_US = timedelta(microseconds=1)


def gap_id(symbol: str, timeframe: str, first_missing_open: datetime) -> str:
    return sha256_hex({"v": GAP_IDENTITY_VERSION, "kind": "bar_gap", "symbol": symbol, "timeframe": timeframe,
                       "first_missing_open": first_missing_open.astimezone(UTC).isoformat()})


@dataclass(frozen=True)
class BarGap:
    gap_id: str
    symbol: str
    timeframe: str
    revealed_by_bar_key: str
    first_missing_open: datetime  # UTC
    missing_intervals: int  # expected openings strictly between the previous and the revealing bar
    aligned_to_stream: bool  # the revealing open is an exact number of timeframe lengths after the previous one

    @property
    def fingerprint(self) -> str:
        return sha256_hex({"v": GAP_IDENTITY_VERSION, "id": self.gap_id, "symbol": self.symbol,
                           "timeframe": self.timeframe, "revealed_by": self.revealed_by_bar_key,
                           "first_missing_open": self.first_missing_open.astimezone(UTC).isoformat(),
                           "missing_intervals": self.missing_intervals, "aligned": self.aligned_to_stream})


def detect_gap(symbol: str, timeframe: str, previous_open: datetime, incoming_open: datetime, duration_ms: int,
               revealed_by_bar_key: str) -> BarGap | None:
    """The gap between two committed openings of one stream, or None when the new bar is contiguous (or overlaps)."""
    dur = timedelta(milliseconds=duration_ms)
    expected = previous_open.astimezone(UTC) + dur
    incoming = incoming_open.astimezone(UTC)
    if incoming <= expected:
        return None
    delta_us, dur_us = (incoming - previous_open.astimezone(UTC)) // _US, dur // _US
    missing = -(-delta_us // dur_us) - 1  # ceil(delta / duration) - 1, integers only
    return BarGap(gap_id(symbol, timeframe, expected), symbol, timeframe, revealed_by_bar_key, expected, missing,
                  delta_us % dur_us == 0)
