"""Candle and ticker validation, batch clean-up and gap detection. Pure functions: deterministic, no I/O.

Nothing here deletes or changes data. It sorts candles into accepted / rejected / conflicting / dropped, and says why,
so the caller can store the accepted ones and record every other outcome in `market_data_issues` (Milestone 2.1).
"""
from collections.abc import Iterable
from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum

from tradeplat.core.decimals import fits_exact_decimal
from tradeplat.core.timeframes import Timeframe
from tradeplat.market_data.closure import DEFAULT_SETTLE_MS, ClosureState, closure_state
from tradeplat.market_data.models import Candle, Ticker


class RejectReason(StrEnum):
    NON_POSITIVE_PRICE = "NON_POSITIVE_PRICE"
    HIGH_BELOW_LOW = "HIGH_BELOW_LOW"
    OPEN_OUTSIDE_RANGE = "OPEN_OUTSIDE_RANGE"
    CLOSE_OUTSIDE_RANGE = "CLOSE_OUTSIDE_RANGE"
    NEGATIVE_VOLUME = "NEGATIVE_VOLUME"
    NEGATIVE_QUOTE_VOLUME = "NEGATIVE_QUOTE_VOLUME"
    VALUE_OUT_OF_RANGE = "VALUE_OUT_OF_RANGE"  # more than 20 integer or 18 fractional digits: cannot be stored exactly
    MISALIGNED_OPEN_TIME = "MISALIGNED_OPEN_TIME"
    CLOSE_TIME_MISMATCH = "CLOSE_TIME_MISMATCH"
    FUTURE_CANDLE = "FUTURE_CANDLE"


def _all_fit(values: Iterable[Decimal | None]) -> bool:
    return all(v is None or fits_exact_decimal(v) for v in values)


def candle_problems(c: Candle) -> tuple[RejectReason, ...]:
    """Everything structurally wrong with one candle, in a fixed order. Empty means structurally valid."""
    out: list[RejectReason] = []
    if min(c.open, c.high, c.low, c.close) <= 0:
        out.append(RejectReason.NON_POSITIVE_PRICE)
    if c.high < c.low:
        out.append(RejectReason.HIGH_BELOW_LOW)
    if not c.low <= c.open <= c.high:
        out.append(RejectReason.OPEN_OUTSIDE_RANGE)
    if not c.low <= c.close <= c.high:
        out.append(RejectReason.CLOSE_OUTSIDE_RANGE)
    if c.volume < 0:
        out.append(RejectReason.NEGATIVE_VOLUME)
    if c.quote_volume is not None and c.quote_volume < 0:
        out.append(RejectReason.NEGATIVE_QUOTE_VOLUME)
    if not _all_fit((c.open, c.high, c.low, c.close, c.volume, c.quote_volume)):
        out.append(RejectReason.VALUE_OUT_OF_RANGE)
    if not c.timeframe.is_aligned(c.open_time_ms):
        out.append(RejectReason.MISALIGNED_OPEN_TIME)
    expected_close = c.open_time_ms + c.timeframe.duration_ms - 1
    if c.provider_close_time_ms is not None and c.provider_close_time_ms != expected_close:
        out.append(RejectReason.CLOSE_TIME_MISMATCH)
    return tuple(out)


def ticker_problems(t: Ticker) -> tuple[str, ...]:
    out: list[str] = []
    if t.last_price <= 0:
        out.append("non_positive_last_price")
    if t.bid is not None and t.bid <= 0:
        out.append("non_positive_bid")
    if t.ask is not None and t.ask <= 0:
        out.append("non_positive_ask")
    if t.bid is not None and t.ask is not None and t.bid > t.ask:
        out.append("bid_above_ask")
    if t.volume_24h < 0 or t.quote_volume_24h < 0:
        out.append("negative_volume")
    if not _all_fit((t.last_price, t.bid, t.ask, t.volume_24h, t.quote_volume_24h, t.price_change_pct_24h)):
        out.append("value_out_of_range")
    return tuple(out)


@dataclass(frozen=True)
class Rejection:
    candle: Candle
    reasons: tuple[RejectReason, ...]


@dataclass(frozen=True)
class Conflict:
    """Copies of one slot that disagree, in the order received, each with its own problems (for investigation)."""
    candidates: tuple[Candle, ...]
    reasons: tuple[tuple[RejectReason, ...], ...]  # reasons[i] belongs to candidates[i]; () means that copy is valid


@dataclass(frozen=True)
class BatchResult:
    accepted: tuple[Candle, ...]  # valid and closed: safe to store
    rejected: tuple[Rejection, ...]
    conflicts: tuple[Conflict, ...]
    forming_dropped: int  # candles still in progress: ignored, not an error
    duplicates_dropped: int  # identical repeats (e.g. overlapping pages): harmless


def normalize_batch(candles: Iterable[Candle], now_ms: int, settle_ms: int = DEFAULT_SETTLE_MS) -> BatchResult:
    """Clean everything fetched in one sync cycle (all pages merged).

    accepted / rejected / counts do not depend on input order. Only `Conflict.candidates` lists the copies in the
    order they arrived, on purpose.

    1. Group by slot (exchange, symbol, timeframe, open time).
    2. Copies of a slot are "identical" only if every value matches, including the exchange's close timestamp.
       Provenance (source, fetch time) does not count. Any disagreement is a Conflict: NEITHER copy is stored,
       valid or not, and all copies are kept with their own problems.
    3. Identical copies collapse to one survivor: the earliest `fetched_at`, then the smallest `source`.
       The survivor alone is then judged: structural problems -> rejected (never silently dropped), opens after
       now -> rejected, still forming -> dropped, otherwise accepted.
    """
    groups: dict[tuple[str, str, int, int], list[Candle]] = {}
    for c in candles:
        # Sort key uses the duration, not the enum, so timeframes order 1m < 5m < ... < 1w.
        groups.setdefault((c.exchange.value, c.symbol, c.timeframe.duration_ms, c.open_time_ms), []).append(c)
    accepted: list[Candle] = []
    rejected: list[Rejection] = []
    conflicts: list[Conflict] = []
    forming = dups = 0
    for key in sorted(groups):
        group = groups[key]
        if len({c.values for c in group}) > 1:
            conflicts.append(Conflict(tuple(group), tuple(candle_problems(c) for c in group)))
            continue
        dups += len(group) - 1
        c = min(group, key=lambda x: (x.fetched_at, x.source))  # a full tie means the copies are equal anyway
        problems = candle_problems(c)
        if problems:
            rejected.append(Rejection(c, problems))
            continue
        match closure_state(c.open_time_ms, c.timeframe, now_ms, settle_ms):
            case ClosureState.CLOSED:
                accepted.append(c)
            case ClosureState.FORMING:
                forming += 1
            case ClosureState.FUTURE:
                rejected.append(Rejection(c, (RejectReason.FUTURE_CANDLE,)))
    return BatchResult(tuple(accepted), tuple(rejected), tuple(conflicts), forming, dups)


@dataclass(frozen=True)
class Gap:
    first_open_ms: int
    last_open_ms: int
    count: int  # number of missing candles


def find_gaps(present_open_ms: Iterable[int], timeframe: Timeframe, start_ms: int, end_ms: int) -> tuple[Gap, ...]:
    """Missing candle slots between `start_ms` and `end_ms` (both inclusive, both on the time grid).

    `present_open_ms` are the opening times already stored; values outside the range are ignored.
    """
    d = timeframe.duration_ms
    if not (timeframe.is_aligned(start_ms) and timeframe.is_aligned(end_ms)) or end_ms < start_ms:
        raise ValueError("start and end must be aligned to the timeframe grid, with start <= end")
    inside = sorted({t for t in present_open_ms if start_ms <= t <= end_ms})
    if any(not timeframe.is_aligned(t) for t in inside):
        raise ValueError("stored candle times must be aligned to the timeframe grid")
    gaps: list[Gap] = []
    previous = start_ms - d  # pretend the slot before the range exists, so a missing first slot counts
    for t in [*inside, end_ms + d]:  # ... and the slot after it, so a missing last slot counts
        if t - previous > d:
            gaps.append(Gap(previous + d, t - d, (t - previous) // d - 1))
        previous = t
    return tuple(gaps)
