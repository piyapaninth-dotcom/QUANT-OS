"""One trusted "now" for the sync worker (rules: docs/DECISIONS.md D-014, D-015).

`trusted_now` is a pure function: it reads no clock, no database and no network, and keeps no hidden state. The
caller passes in its local time, its latest clock measurement and the last result it accepted.

The trust decision itself belongs to `closure.exchange_now_ms`. This module never repeats those rules; if that
function says no, the answer here is no, and no later check can turn it into a yes.

The time to use for candles is `effective_ms = min(exchange_ms, local_ms)`. Give it to `normalize_batch` as `now_ms`:
a candle is then accepted only if it is closed (settle margin included) on BOTH clocks.

Caller contract (the worker, Milestone 2.3d, must follow it):
  * keep `previous` = the last `TrustedNow` you received; replace it ONLY when you receive a new `TrustedNow`;
  * never replace it with a `ClockRefusal`, and never use an old `TrustedNow` instead of a refused current one;
  * on any `ClockRefusal`, store no candles this cycle.

Limit: regression checks only work while the caller keeps `previous`. A worker that restarts begins with
`previous=None`, so a clock moved backwards across a restart is NOT detected here.
"""
from dataclasses import dataclass
from enum import StrEnum

from tradeplat.market_data.closure import ClockOffset, exchange_now_ms


@dataclass(frozen=True)
class TrustedNow:
    local_ms: int  # the local reading that was accepted
    exchange_ms: int  # the exchange's time, exactly as closure.exchange_now_ms produced it
    effective_ms: int  # min(exchange_ms, local_ms): the only time to give normalize_batch
    suspicious: bool  # the offset is usable but large (closure.OFFSET_WARN_MS): log a warning


class ClockRefusal(StrEnum):
    """Why no trusted time exists right now. The cycle must store nothing."""

    NO_OFFSET = "NO_OFFSET"  # nothing has been measured yet
    OFFSET_NOT_TRUSTED = "OFFSET_NOT_TRUSTED"  # exchange_now_ms refused it (implausible, too old, ...)
    LOCAL_CLOCK_BACKWARDS = "LOCAL_CLOCK_BACKWARDS"  # local time is earlier than in the last accepted result
    EFFECTIVE_TIME_REGRESSED = "EFFECTIVE_TIME_REGRESSED"  # effective time is earlier than in the last accepted result


def trusted_now(
    local_now_ms: int,
    offset: ClockOffset | None,
    previous: TrustedNow | None = None,
) -> TrustedNow | ClockRefusal:
    """A trusted time, or the reason there is none. Checks run in this order and the first failure wins."""
    if offset is None:
        return ClockRefusal.NO_OFFSET
    exchange_ms = exchange_now_ms(local_now_ms, offset)  # the single authority on offset trust
    if exchange_ms is None:
        return ClockRefusal.OFFSET_NOT_TRUSTED
    effective_ms = min(exchange_ms, local_now_ms)
    if previous is not None:  # zero tolerance: equal is fine, earlier is refused
        if local_now_ms < previous.local_ms:
            return ClockRefusal.LOCAL_CLOCK_BACKWARDS
        if effective_ms < previous.effective_ms:
            return ClockRefusal.EFFECTIVE_TIME_REGRESSED
    return TrustedNow(local_now_ms, exchange_ms, effective_ms, offset.is_suspicious)
