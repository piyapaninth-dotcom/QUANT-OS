"""The trusted-time supplier for /health (D-039): the latest clock measurement, handed over in a small local file.

The process that talks to the exchange saves the measurement it already made; the API only reads it. Nothing here
contacts a network. Trust is decided by trusted_clock/closure, so a measurement older than 10 minutes (or from the
"future" of this computer's clock) gives a refusal and every series stays UNKNOWN. The local clock alone is never used.
The system's monotonic clock is saved too: if the wall clock and it disagree about how long ago the measurement was,
the computer's clock was changed (or the computer restarted) and there is no time until the next measurement.
"""
import json
import logging
import os
import threading
import time
from collections.abc import Callable
from pathlib import Path

from tradeplat.core.config import STATE_DIR
from tradeplat.market_data.closure import OFFSET_WARN_MS, ClockOffset
from tradeplat.market_data.trusted_clock import ClockRefusal, TrustedNow, trusted_now

PATH = STATE_DIR / "clock_offset.local"
log = logging.getLogger(__name__)


def _monotonic_ms() -> int:
    return time.monotonic_ns() // 1_000_000  # one clock for every process on this machine, unaffected by clock changes


def save(offset: ClockOffset, path: Path = PATH, *, mono_ms: Callable[[], int] = _monotonic_ms) -> None:
    """Never raises for a file problem: losing the note only means /health says UNKNOWN."""
    temp = path.with_name(path.name + ".tmp")
    try:
        temp.write_text(json.dumps({"offset_ms": offset.offset_ms, "measured_at_ms": offset.measured_at_ms,
                                    "mono_ms": mono_ms()}), encoding="utf-8")
        os.replace(temp, path)  # a reader sees the old file or the new one, never half of one
    except OSError as exc:
        log.warning("the clock measurement was not saved (%s)", type(exc).__name__)


def _load(path: Path) -> tuple[ClockOffset, int] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8")[:1_000])
        offset_ms, measured_at_ms, mono = data["offset_ms"], data["measured_at_ms"], data["mono_ms"]
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        return None
    if not all(type(v) is int for v in (offset_ms, measured_at_ms, mono)):
        return None
    return ClockOffset(offset_ms, measured_at_ms), mono


class ClockFileTime:
    """Call it for the exchange's time in ms, or the reason there is none. Remembers the last answer it gave, so it
    never goes backwards while the API runs."""

    def __init__(self, path: Path = PATH, *, local_ms: Callable[[], int] = lambda: time.time_ns() // 1_000_000,
                 mono_ms: Callable[[], int] = _monotonic_ms) -> None:
        self._path, self._local_ms, self._mono_ms = path, local_ms, mono_ms
        self._previous: TrustedNow | None = None
        self._lock = threading.Lock()  # /health runs on several threads; the order check needs one at a time

    def __call__(self) -> int | ClockRefusal | None:
        with self._lock:
            loaded = _load(self._path)
            if loaded is None:
                return None
            offset, saved_mono = loaded
            now = self._local_ms()
            if abs((now - offset.measured_at_ms) - (self._mono_ms() - saved_mono)) > OFFSET_WARN_MS:
                return ClockRefusal.OFFSET_NOT_TRUSTED
            got = trusted_now(now, offset, self._previous)
            if isinstance(got, ClockRefusal):
                return got
            self._previous = got
            return got.exchange_ms
