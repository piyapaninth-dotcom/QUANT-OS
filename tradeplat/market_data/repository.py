"""Storing and reading market data. CANDLES ARE INSERT-ONLY here (D-015).

`store_candles` can add a candle that is not stored yet. A candle that is already stored is never touched: an
identical copy is skipped, a different copy is recorded as an issue with both versions in full, and the stored one
stays. The only code that ever changes a stored candle is the audited correction in corrections.py.

Functions run inside the caller's transaction (`with sessions() as s, s.begin():`), so candles and issues from one
batch commit together or not at all. Candles must already have passed `normalize_batch`; this module re-checks the
structural rules and refuses bad input instead of storing it.

CLOSURE IS THE CALLER'S JOB. `store_candles` is a persistence layer: it does not establish that a candle is closed
(it will store one that is still forming, or one dated in the future). The caller must pass only candles that have
passed validation AND the closure rule (closure.py). Milestone 2.3's worker must apply the conservative clock rule
`effective_time = min(exchange_now, local_now)`: a candle must satisfy the settlement rule against BOTH clocks, and if
either clock is unavailable or untrustworthy it fails closed and stores nothing (D-015).

SYNC STATE (D-018). `newest_open_time_ms` is a high-water mark: the newest usable candle (inserted, or identical to the
stored one). It does NOT say that earlier candles are all present; only `stored_gaps` answers that.

CONCURRENCY CONTRACT (see D-015; `lease.store_batch_fenced` does the retry, D-018): two writers inserting the same slot
at the same moment is not resolved here. The first commit wins; the second's INSERT hits the primary key and raises
`sqlalchemy.exc.IntegrityError`, which rolls back that writer's WHOLE batch (candles and issues). Nothing stored is ever
overwritten. What the loser fetched is NOT recorded by this failed attempt: the caller must roll back, retry in a fresh
transaction (which re-reads the stored candle and records any difference as an issue) and never drop the data.
"""
import hashlib
import json
import re
from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from tradeplat.core.decimals import canonical_text
from tradeplat.core.logging import redact
from tradeplat.core.timeframes import Timeframe
from tradeplat.db import CandleRow, MarketDataIssue, SyncStateRow, as_utc, utcnow
from tradeplat.market_data.models import SYMBOL_PATTERN, Candle, Exchange
from tradeplat.market_data.providers.base import ProviderError
from tradeplat.market_data.validation import BatchResult, Gap, candle_problems, find_gaps

type Series = tuple[Exchange, str, Timeframe]


class IssueKind(StrEnum):
    CONFLICTING_CANDLE = "conflicting_candle"  # a fetched candle differs from the stored one
    CONFLICTING_DUPLICATE = "conflicting_duplicate_in_response"  # copies in one fetch disagree; none stored
    INVALID_CANDLE = "invalid_candle"  # failed validation; not stored


@dataclass(frozen=True)
class StoreResult:
    inserted: int = 0
    already_stored: int = 0  # identical to what is stored: skipped
    conflicts_with_stored: int = 0
    rejected_recorded: int = 0
    duplicate_conflicts_recorded: int = 0
    # newest open time among inserted and identical candles; meaningful for a single series only
    newest_usable_ms: int | None = field(default=None, compare=False)

    def __add__(self, other: StoreResult) -> StoreResult:
        newest = max((t for t in (self.newest_usable_ms, other.newest_usable_ms) if t is not None), default=None)
        total = StoreResult(*(a + b for a, b in zip(self._tuple(), other._tuple(), strict=True)))
        return replace(total, newest_usable_ms=newest)

    @property
    def no_usable_candle(self) -> bool:
        """Committed, but unhealthy: only conflicts and rejections arrived."""
        bad = self.conflicts_with_stored + self.rejected_recorded + self.duplicate_conflicts_recorded
        return self.inserted + self.already_stored == 0 and bad > 0

    def _tuple(self) -> tuple[int, ...]:
        return (self.inserted, self.already_stored, self.conflicts_with_stored, self.rejected_recorded,
                self.duplicate_conflicts_recorded)


# --- conversion ---

def candle_to_row(c: Candle) -> CandleRow:
    return CandleRow(
        exchange=c.exchange.value, symbol=c.symbol, timeframe=c.timeframe.value, open_time_ms=c.open_time_ms,
        open=c.open, high=c.high, low=c.low, close=c.close, volume=c.volume, quote_volume=c.quote_volume,
        trade_count=c.trade_count, provider_close_time_ms=c.provider_close_time_ms, source=c.source,
        fetched_at=c.fetched_at, revision=1,
    )


def row_to_candle(r: CandleRow) -> Candle:
    return Candle(
        exchange=Exchange(r.exchange), symbol=r.symbol, timeframe=Timeframe(r.timeframe), open_time_ms=r.open_time_ms,
        open=r.open, high=r.high, low=r.low, close=r.close, volume=r.volume, quote_volume=r.quote_volume,
        trade_count=r.trade_count, provider_close_time_ms=r.provider_close_time_ms, source=r.source,
        fetched_at=as_utc(r.fetched_at),
    )


def candle_json(c: Candle) -> dict[str, Any]:
    """Every field as plain JSON (decimals as plain strings, time as UTC): what an issue stores permanently."""
    return c.model_dump(mode="json")


def candle_from_json(data: dict[str, Any]) -> Candle:
    return Candle.model_validate_json(json.dumps(data))


def _slot(c: Candle) -> tuple[str, str, str, int]:
    return c.exchange.value, c.symbol, c.timeframe.value, c.open_time_ms


def _fingerprint(kind: IssueKind, slot: tuple[str, str, str, int], *parts: Any) -> str:
    """Same problem about the same slot gives the same fingerprint, whatever the provenance or number formatting."""
    payload = json.dumps([kind.value, slot, parts], sort_keys=True)
    return hashlib.sha256(payload.encode()).hexdigest()


def _value_part(c: Candle) -> list[Any]:
    return [canonical_text(v) if isinstance(v, Decimal) else v for v in c.values]


# --- issues ---

def record_issue(
    s: Session, *, kind: IssueKind, slot: tuple[str, str, str, int], detail: str, fingerprint: str,
    stored_values: dict[str, Any] | None, proposed_values: list[dict[str, Any]] | None, now: datetime,
    severity: str = "ERROR",
) -> MarketDataIssue:
    """Add an issue, or count another occurrence of one already recorded (open or resolved: a decision stands)."""
    existing = s.scalar(select(MarketDataIssue).where(MarketDataIssue.fingerprint == fingerprint))
    if existing is not None:
        existing.occurrences += 1
        existing.last_seen_at = now
        return existing
    exchange, symbol, timeframe, open_time_ms = slot
    issue = MarketDataIssue(
        exchange=exchange, symbol=symbol, timeframe=timeframe, open_time_ms=open_time_ms, kind=kind.value,
        severity=severity, detail=detail[:500], stored_values=stored_values, proposed_values=proposed_values,
        fingerprint=fingerprint, occurrences=1, first_seen_at=now, last_seen_at=now, status="OPEN",
    )
    s.add(issue)
    s.flush()
    return issue


# --- writing ---

def store_candles(s: Session, candles: Iterable[Candle], *, now: datetime | None = None) -> StoreResult:
    now = now or utcnow()
    batch = list(candles)
    seen: set[tuple[str, str, str, int]] = set()
    for c in batch:
        problems = candle_problems(c)
        if problems:
            raise ValueError(f"refusing to store invalid candle {_slot(c)}: {[p.value for p in problems]}")
        if _slot(c) in seen:
            raise ValueError(f"two candles for slot {_slot(c)}: run normalize_batch first")
        seen.add(_slot(c))
    series: dict[tuple[str, str, str], list[Candle]] = defaultdict(list)
    for c in batch:
        series[_slot(c)[:3]].append(c)

    new_rows: list[CandleRow] = []
    usable: list[int] = []
    already = conflicts = 0
    for (exchange, symbol, timeframe), group in series.items():
        low, high = min(c.open_time_ms for c in group), max(c.open_time_ms for c in group)
        stored = {
            r.open_time_ms: r for r in s.scalars(select(CandleRow).where(
                CandleRow.exchange == exchange, CandleRow.symbol == symbol, CandleRow.timeframe == timeframe,
                CandleRow.open_time_ms.between(low, high)))
        }
        for c in group:
            row = stored.get(c.open_time_ms)
            if row is None:
                new_rows.append(candle_to_row(c))
                usable.append(c.open_time_ms)
                continue
            existing = row_to_candle(row)
            if existing.values == c.values:
                already += 1
                usable.append(c.open_time_ms)
                continue
            conflicts += 1
            record_issue(
                s, kind=IssueKind.CONFLICTING_CANDLE, slot=_slot(c), now=now,
                detail="A fetched candle differs from the stored one. The stored candle was kept.",
                # The stored revision is part of the identity: the same proposal against a corrected candle is a NEW
                # question for the operator, while the same proposal against the same revision just counts again.
                fingerprint=_fingerprint(IssueKind.CONFLICTING_CANDLE, _slot(c), _value_part(c), row.revision),
                stored_values={**candle_json(existing), "revision": row.revision},
                proposed_values=[candle_json(c)],
            )
    s.add_all(new_rows)  # a primary-key clash here (a concurrent writer) fails loudly and rolls the batch back
    s.flush()
    return StoreResult(inserted=len(new_rows), already_stored=already, conflicts_with_stored=conflicts,
                       newest_usable_ms=max(usable, default=None))


def store_batch(s: Session, result: BatchResult, *, now: datetime | None = None) -> StoreResult:
    """Store what `normalize_batch` accepted and record everything it rejected or found conflicting."""
    now = now or utcnow()
    total = store_candles(s, result.accepted, now=now)
    rejected = 0
    for rejection in result.rejected:
        c, names = rejection.candle, [r.value for r in rejection.reasons]
        record_issue(
            s, kind=IssueKind.INVALID_CANDLE, slot=_slot(c), now=now,
            detail=f"Rejected, not stored: {', '.join(names)}",
            fingerprint=_fingerprint(IssueKind.INVALID_CANDLE, _slot(c), _value_part(c), names),
            stored_values=None, proposed_values=[candle_json(c)],
        )
        rejected += 1
    duplicates = 0
    for conflict in result.conflicts:
        first = conflict.candidates[0]
        notes = "; ".join(f"copy {i + 1}: {', '.join(r.value for r in rs) or 'valid'}"
                          for i, rs in enumerate(conflict.reasons))
        record_issue(
            s, kind=IssueKind.CONFLICTING_DUPLICATE, slot=_slot(first), now=now,
            detail=f"Copies in one response disagree. None was stored. {notes}",
            fingerprint=_fingerprint(IssueKind.CONFLICTING_DUPLICATE, _slot(first),
                                     sorted(json.dumps(_value_part(c)) for c in conflict.candidates)),
            stored_values=None, proposed_values=[candle_json(c) for c in conflict.candidates],  # arrival order
        )
        duplicates += 1
    return total + StoreResult(rejected_recorded=rejected, duplicate_conflicts_recorded=duplicates)


# --- sync state (written only through lease.py) ---

def check_series(series: Series, batch: BatchResult | None = None) -> None:
    """Refuse a malformed series, or a batch holding a candle of another one. Nothing is filtered out."""
    exchange, symbol, timeframe = series
    if not isinstance(exchange, Exchange) or not isinstance(timeframe, Timeframe):
        raise TypeError("series must be (Exchange, symbol, Timeframe)")
    if not re.fullmatch(SYMBOL_PATTERN, symbol):
        raise ValueError(f"invalid symbol in series: {symbol!r}")
    if batch is None:
        return
    duplicates = [c for conflict in batch.conflicts for c in conflict.candidates]
    candles = [*batch.accepted, *(r.candle for r in batch.rejected), *duplicates]
    for c in candles:
        if (c.exchange, c.symbol, c.timeframe) != series:
            raise ValueError(f"candle {_slot(c)} does not belong to the series being written")


def read_sync_state(s: Session, series: Series) -> SyncStateRow | None:
    exchange, symbol, timeframe = series
    return s.scalar(select(SyncStateRow).where(
        SyncStateRow.exchange == exchange.value, SyncStateRow.symbol == symbol,
        SyncStateRow.timeframe == timeframe.value))


def _attempted(series: Series, row: SyncStateRow | None, now: datetime) -> SyncStateRow:
    exchange, symbol, timeframe = series
    state = row or SyncStateRow(exchange=exchange.value, symbol=symbol, timeframe=timeframe.value,
                                consecutive_failures=0)
    state.last_attempt_at = now
    return state


def apply_batch_to_sync_state(
    s: Session, series: Series, row: SyncStateRow | None, result: StoreResult, now: datetime
) -> None:
    """`row` must have been read BEFORE the batch was stored: this runs no query, so it triggers no early flush."""
    state = _attempted(series, row, now)
    if result.no_usable_candle:
        state.consecutive_failures += 1
        state.last_error = (f"no usable candle: {result.conflicts_with_stored} conflicting, "
                            f"{result.rejected_recorded} rejected, "
                            f"{result.duplicate_conflicts_recorded} disagreeing duplicates")
    else:
        if result.newest_usable_ms is not None:
            old = state.newest_open_time_ms
            state.newest_open_time_ms = result.newest_usable_ms if old is None else max(old, result.newest_usable_ms)
        state.last_success_at = now
        state.consecutive_failures = 0
        state.last_error = None
    s.add(state)


def sync_error_text(error: BaseException) -> str:
    """The class name, plus the endpoint path for provider errors. Never the message: it can carry SQL values,
    URLs or parts of a response."""
    text = type(error).__name__
    if isinstance(error, ProviderError) and error.endpoint:
        text = f"{text} at {error.endpoint.partition('?')[0]}"
    return redact(text)[:500]


def apply_failure_to_sync_state(
    s: Session, series: Series, row: SyncStateRow | None, error: BaseException, now: datetime
) -> None:
    state = _attempted(series, row, now)
    state.consecutive_failures += 1
    state.last_error = sync_error_text(error)
    s.add(state)


# --- reading ---

def read_candles(
    s: Session, exchange: Exchange, symbol: str, timeframe: Timeframe, *,
    start_ms: int | None = None, end_ms: int | None = None, limit: int = 1000,
) -> list[Candle]:
    """Stored candles, oldest first, with start and end inclusive. Revision numbers are not part of a Candle."""
    query = select(CandleRow).where(CandleRow.exchange == exchange.value, CandleRow.symbol == symbol,
                                    CandleRow.timeframe == timeframe.value)
    if start_ms is not None:
        query = query.where(CandleRow.open_time_ms >= start_ms)
    if end_ms is not None:
        query = query.where(CandleRow.open_time_ms <= end_ms)
    rows = s.scalars(query.order_by(CandleRow.open_time_ms).limit(limit))
    return [row_to_candle(r) for r in rows]


def stored_open_times(
    s: Session, exchange: Exchange, symbol: str, timeframe: Timeframe, start_ms: int, end_ms: int
) -> Sequence[int]:
    return list(s.scalars(select(CandleRow.open_time_ms).where(
        CandleRow.exchange == exchange.value, CandleRow.symbol == symbol, CandleRow.timeframe == timeframe.value,
        CandleRow.open_time_ms.between(start_ms, end_ms)).order_by(CandleRow.open_time_ms)))


def stored_gaps(
    s: Session, exchange: Exchange, symbol: str, timeframe: Timeframe, start_ms: int, end_ms: int
) -> tuple[Gap, ...]:
    """Candle slots between start and end (both on the time grid) that are NOT stored. Invents nothing."""
    return find_gaps(stored_open_times(s, exchange, symbol, timeframe, start_ms, end_ms), timeframe, start_ms, end_ms)
