"""A pure planner for historical candle backfill (M2-C2b). No database, clock, network or global state.

Given the missing slots of ONE series (derived from committed storage by the caller, for example with `stored_gaps`),
it says which bounded requests would fetch them. It plans; it does not fetch, store, record absence or judge whether a
slot exists at the exchange. A planned slot is still MISSING until a real candle has been stored.

RANGE SEMANTICS. Every start and end is a candle OPEN time in UTC milliseconds on the series grid (weeks on the Monday
grid) and both ends are INCLUSIVE, like `find_gaps`. The target range [target_start_ms, target_end_ms] is explicit
configuration: nothing is guessed, there is no implicit "all history" and no listing date is inferred. The CALLER must
choose `target_end_ms` no later than the newest slot that is closed at the trusted instant; this module does not read
a clock and cannot judge closure.

BUDGET. At most `max_requests` requests (default 4, hard maximum 16) of at most `max_candles_per_request` slots
(hard maximum 1000, the exchange page limit). Work that does not fit is DEFERRED and reported, never dropped, and a
plan that defers anything says `covers_all_missing` is False.

ORDER. Oldest missing slot first; requests never overlap, never touch a slot that is not in a gap, and consecutive
requests of one gap are consecutive chunks of at most `max_candles_per_request` slots.

INPUT. Gaps may arrive in any order and are normalised. A malformed, unaligned, out-of-target, overlapping, duplicate
or adjacent gap is REFUSED, not merged: adjacent gaps cannot come from `find_gaps`, so they mean the input is wrong.
"""
import re
from collections.abc import Sequence
from dataclasses import dataclass

from tradeplat.core.timeframes import Timeframe
from tradeplat.market_data.models import SYMBOL_PATTERN, Exchange
from tradeplat.market_data.validation import Gap

DEFAULT_MAX_REQUESTS = 4
HARD_MAX_REQUESTS = 16
MAX_CANDLES_PER_REQUEST = 1_000  # the exchange's page limit


class InvalidBackfillInput(ValueError):
    """The series, range, gaps or budget cannot be planned from. Nothing is repaired or guessed."""


@dataclass(frozen=True)
class FetchRequest:
    """One bounded request: candle open times first_open_ms..last_open_ms inclusive, `slots` of them."""
    exchange: Exchange
    symbol: str
    timeframe: Timeframe
    start_ms: int
    end_ms: int
    slots: int


@dataclass(frozen=True)
class BackfillPlan:
    exchange: Exchange
    symbol: str
    timeframe: Timeframe
    target_start_ms: int
    target_end_ms: int
    requests: tuple[FetchRequest, ...]
    total_missing_slots: int
    requested_slots: int
    deferred_slots: int
    remaining_gaps: tuple[Gap, ...]  # what the plan does NOT cover, oldest first
    covers_all_missing: bool  # True only when nothing is deferred; says nothing about what the exchange holds


def _int(value: object, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise InvalidBackfillInput(f"{name} must be an integer")
    return value


def plan_backfill(
    series: tuple[Exchange, str, Timeframe],
    target_start_ms: int,
    target_end_ms: int,
    gaps: Sequence[Gap],
    *,
    max_requests: int = DEFAULT_MAX_REQUESTS,
    max_candles_per_request: int = MAX_CANDLES_PER_REQUEST,
) -> BackfillPlan:
    if not (isinstance(series, tuple) and len(series) == 3):
        raise InvalidBackfillInput("series is (exchange, symbol, timeframe)")
    exchange, symbol, timeframe = series
    if not isinstance(exchange, Exchange) or not isinstance(timeframe, Timeframe):
        raise InvalidBackfillInput("series is (Exchange, symbol, Timeframe)")
    if not isinstance(symbol, str) or not re.fullmatch(SYMBOL_PATTERN, symbol):
        raise InvalidBackfillInput("invalid symbol")
    start, end = _int(target_start_ms, "target_start_ms"), _int(target_end_ms, "target_end_ms")
    if not (timeframe.is_aligned(start) and timeframe.is_aligned(end)) or end < start:
        raise InvalidBackfillInput("the target range must be on the timeframe grid with start <= end")
    budget = _int(max_requests, "max_requests")
    if not 1 <= budget <= HARD_MAX_REQUESTS:
        raise InvalidBackfillInput(f"max_requests must be between 1 and {HARD_MAX_REQUESTS}")
    page = _int(max_candles_per_request, "max_candles_per_request")
    if not 1 <= page <= MAX_CANDLES_PER_REQUEST:
        raise InvalidBackfillInput(f"max_candles_per_request must be between 1 and {MAX_CANDLES_PER_REQUEST}")
    if isinstance(gaps, str | bytes) or not isinstance(gaps, Sequence):
        raise InvalidBackfillInput("gaps must be a sequence of Gap")

    step = timeframe.duration_ms
    ordered = sorted(_checked(gaps, timeframe, start, end), key=lambda g: g.first_open_ms)
    for earlier, later in zip(ordered, ordered[1:], strict=False):
        if later.first_open_ms <= earlier.last_open_ms + step:  # overlap, duplicate or adjacent
            raise InvalidBackfillInput("gaps overlap, repeat or touch: the input is not a canonical gap list")

    requests: list[FetchRequest] = []
    remaining: list[Gap] = []
    for gap in ordered:
        position = gap.first_open_ms
        while position <= gap.last_open_ms and len(requests) < budget:
            last = min(gap.last_open_ms, position + (page - 1) * step)
            requests.append(FetchRequest(exchange, symbol, timeframe, position, last, (last - position) // step + 1))
            position = last + step
        if position <= gap.last_open_ms:  # budget ran out inside or before this gap
            remaining.append(Gap(position, gap.last_open_ms, (gap.last_open_ms - position) // step + 1))
    total = sum(g.count for g in ordered)
    requested = sum(r.slots for r in requests)
    deferred = sum(g.count for g in remaining)
    if requested + deferred != total:  # pragma: no cover  (an invariant; a failure here is a bug, never data)
        raise AssertionError("slot accounting does not add up")
    return BackfillPlan(exchange, symbol, timeframe, start, end, tuple(requests), total, requested, deferred,
                        tuple(remaining), deferred == 0)


def _checked(gaps: Sequence[Gap], timeframe: Timeframe, start: int, end: int) -> list[Gap]:
    step = timeframe.duration_ms
    out: list[Gap] = []
    for gap in gaps:
        if not isinstance(gap, Gap):
            raise InvalidBackfillInput("every gap must be a Gap")
        first, last, count = (_int(gap.first_open_ms, "gap start"), _int(gap.last_open_ms, "gap end"),
                              _int(gap.count, "gap count"))
        if not (timeframe.is_aligned(first) and timeframe.is_aligned(last)) or last < first:
            raise InvalidBackfillInput("a gap must be on the timeframe grid with start <= end")
        if count != (last - first) // step + 1:
            raise InvalidBackfillInput("a gap's count does not match its range")
        if first < start or last > end:
            raise InvalidBackfillInput("a gap lies outside the target range")
        out.append(gap)
    return out
