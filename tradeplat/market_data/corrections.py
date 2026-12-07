"""Closing a market-data issue by hand, and the ONLY code allowed to change a stored candle (D-015).

Two decisions exist:
  * keep the stored candle (issue closed, candle untouched);
  * replace it with one of the proposed versions (candle updated, `revision` +1).

Rules, enforced here and tested:
  * The actor is always `local-operator` (core/identity.py). No function takes an actor, so a caller cannot spoof one.
  * A meaningful written reason is required.
  * The original candle stays on file forever: it is already inside the issue (`stored_values`), which is never
    deleted or edited, and it is copied again into the audit_log entry together with the new version.
  * The issue update, the candle update and the audit_log entry happen in the caller's ONE transaction. Everything is
    checked before anything is changed; if any step fails, the caller's rollback undoes all of it.
  * Concurrency: the checks above are only for friendly error messages. The real guard is that both writes are
    CONDITIONAL UPDATEs with a row-count check: the candle is updated only `WHERE revision = <the revision we read>`,
    the issue only `WHERE status = 'OPEN'`. Two operators resolving the same issue at once cannot both win: the second
    UPDATE matches 0 rows (on PostgreSQL it first waits for the other transaction's row lock, then re-checks), raises,
    and the caller rolls back. The audit entry is written last, so a refused or stale attempt never leaves one.
    The caller MUST run these functions inside `with session.begin():` so that the exception rolls everything back.
  * A stale issue is refused: if the stored candle is no longer the one the issue recorded (for example it was already
    corrected), nothing is replaced.
"""
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Any, cast

from sqlalchemy import Result, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.orm import Session

from tradeplat.core.identity import LOCAL_OPERATOR
from tradeplat.db import CandleRow, MarketDataIssue, audit, utcnow
from tradeplat.market_data.repository import IssueKind, candle_from_json, candle_json, row_to_candle
from tradeplat.market_data.validation import candle_problems

MIN_REASON_CHARS = 15
MIN_REASON_WORDS = 3
MIN_REASON_DISTINCT_CHARS = 6
MAX_REASON_CHARS = 500


class Resolution(StrEnum):
    KEPT_STORED = "KEPT_STORED"
    REPLACED_WITH_PROPOSED = "REPLACED_WITH_PROPOSED"


@dataclass(frozen=True)
class CorrectionResult:
    issue_id: int
    resolution: Resolution
    new_revision: int | None  # only when a candle was replaced


def validate_reason(reason: str) -> str:
    """A real sentence, not 'ok' or 'aaaa aaaa aaaa'. Returns the trimmed text."""
    text = " ".join(reason.split())
    if (len(text) < MIN_REASON_CHARS or len(text.split()) < MIN_REASON_WORDS
            or len(set(text.lower().replace(" ", ""))) < MIN_REASON_DISTINCT_CHARS):
        raise ValueError(
            f"reason is too short to be meaningful: write at least {MIN_REASON_WORDS} words "
            f"({MIN_REASON_CHARS}+ characters) saying why this decision is right")
    if len(text) > MAX_REASON_CHARS:
        raise ValueError(f"reason is longer than {MAX_REASON_CHARS} characters")
    return text


def _open_issue(s: Session, issue_id: int) -> MarketDataIssue:
    issue = s.get(MarketDataIssue, issue_id)
    if issue is None:
        raise ValueError(f"issue {issue_id} does not exist")
    if issue.status != "OPEN":
        raise ValueError(f"issue {issue_id} is already {issue.status} ({issue.resolution})")
    return issue


def _expect_one_row(result: Result[Any], message: str) -> None:
    if cast("CursorResult[Any]", result).rowcount != 1:
        raise ValueError(message)


def _close(s: Session, issue: MarketDataIssue, resolution: Resolution, reason: str, now: datetime) -> None:
    """Close the issue only if it is still OPEN (a conditional UPDATE: the loser of a race changes nothing)."""
    result = s.execute(
        update(MarketDataIssue).where(MarketDataIssue.id == issue.id, MarketDataIssue.status == "OPEN")
        .values(status="RESOLVED", resolution=resolution.value, resolution_reason=reason, resolved_at=now,
                resolved_by=LOCAL_OPERATOR)
        .execution_options(synchronize_session=False))
    _expect_one_row(result, f"issue {issue.id} was resolved by someone else just now: nothing was changed")
    s.expire(issue)


def keep_stored(s: Session, issue_id: int, reason: str, *, now: datetime | None = None) -> CorrectionResult:
    """Close an issue and leave every stored candle exactly as it is."""
    reason, now = validate_reason(reason), now or utcnow()
    issue = _open_issue(s, issue_id)
    _close(s, issue, Resolution.KEPT_STORED, reason, now)
    audit(s, LOCAL_OPERATOR, "market_issue_closed", issue_id=issue.id, decision=Resolution.KEPT_STORED.value,
          reason=reason, kind=issue.kind, exchange=issue.exchange, symbol=issue.symbol, timeframe=issue.timeframe,
          open_time_ms=issue.open_time_ms)
    return CorrectionResult(issue_id, Resolution.KEPT_STORED, None)


def replace_with_proposed(
    s: Session, issue_id: int, candidate: int, reason: str, *, now: datetime | None = None
) -> CorrectionResult:
    """Replace the stored candle with the issue's `candidate`-th proposed version (0 = the first)."""
    reason, now = validate_reason(reason), now or utcnow()
    issue = _open_issue(s, issue_id)
    if issue.kind != IssueKind.CONFLICTING_CANDLE:
        raise ValueError(f"only {IssueKind.CONFLICTING_CANDLE.value} issues can replace a stored candle")
    proposals = issue.proposed_values or []
    if not 0 <= candidate < len(proposals):
        raise ValueError(f"candidate {candidate} does not exist: this issue has {len(proposals)}")
    proposed = candle_from_json(proposals[candidate])
    if problems := candle_problems(proposed):
        raise ValueError(f"the proposed candle is itself invalid: {[p.value for p in problems]}")
    key = (proposed.exchange.value, proposed.symbol, proposed.timeframe.value, proposed.open_time_ms)
    if key != (issue.exchange, issue.symbol, issue.timeframe, issue.open_time_ms):
        raise ValueError("the proposed candle belongs to a different slot than the issue")
    row = s.get(CandleRow, key)
    if row is None:
        raise ValueError("the stored candle no longer exists")
    snapshot = dict(issue.stored_values or {})
    recorded_revision = snapshot.pop("revision", None)
    stored = row_to_candle(row)
    if row.revision != recorded_revision or stored.values != candle_from_json(snapshot).values:
        raise ValueError("stale issue: the stored candle changed since this issue was recorded")
    if proposed.values == stored.values:
        raise ValueError("the proposed candle is identical to the stored one: nothing to replace")

    # Everything is checked. From here on we only change things, all inside the caller's transaction.
    old_revision, original = row.revision, {**candle_json(stored), "revision": row.revision}
    new_revision = old_revision + 1
    changed = s.execute(
        update(CandleRow).where(
            CandleRow.exchange == key[0], CandleRow.symbol == key[1], CandleRow.timeframe == key[2],
            CandleRow.open_time_ms == key[3], CandleRow.revision == old_revision)  # the revision we checked above
        .values(
            open=proposed.open, high=proposed.high, low=proposed.low, close=proposed.close, volume=proposed.volume,
            quote_volume=proposed.quote_volume, trade_count=proposed.trade_count,
            provider_close_time_ms=proposed.provider_close_time_ms, source=proposed.source,
            fetched_at=proposed.fetched_at, revision=new_revision)
        .execution_options(synchronize_session=False))
    _expect_one_row(changed, "stale: the stored candle was corrected by someone else just now: nothing was changed")
    s.expire(row)
    _close(s, issue, Resolution.REPLACED_WITH_PROPOSED, reason, now)
    audit(s, LOCAL_OPERATOR, "market_candle_corrected", issue_id=issue.id,
          decision=Resolution.REPLACED_WITH_PROPOSED.value, reason=reason, exchange=issue.exchange,
          symbol=issue.symbol, timeframe=issue.timeframe, open_time_ms=issue.open_time_ms,
          candidate=candidate, old_revision=old_revision, new_revision=new_revision,
          original_values=original, new_values={**candle_json(proposed), "revision": new_revision})
    s.flush()
    return CorrectionResult(issue_id, Resolution.REPLACED_WITH_PROPOSED, new_revision)
