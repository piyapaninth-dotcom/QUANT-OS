"""Durable, append-only storage of research-signal lifecycles (M4.9d). PostgreSQL only.

WHAT IT IS: the one place that writes `signal_*` rows (migration 0006). It applies the pure lifecycle functions
(`submit`, `invalidate`, `expire_due`) to the verified stored log and writes the resulting events, revisions and the
stream counter in ONE short transaction. It never evaluates a strategy, never touches orders, portfolios, balances or
the risk engine, and never talks to a provider. It is research bookkeeping, not an execution path.

PLACEMENT: `tradeplat/signals/`, not `tradeplat/strategies/`: the strategies package is pure by test (no database or
sqlalchemy imports) and must stay so.

TRANSACTION CONTRACT (same shape as the worker lease, D-017; no private lease helper is reused):
- No public function takes or returns a Session or Connection. This module opens, commits and rolls back.
- READ COMMITTED, `lock_timeout` / `statement_timeout` / `idle_in_transaction_session_timeout` set per transaction.
- The stream row is locked with SELECT ... FOR UPDATE; everything for that stream is serialised behind it.
- Nothing is read or decided before the lock: the log is loaded AFTER it, verified completely, and only then extended.
- Event times are the caller's trusted milliseconds. The database clock is used for audit columns only.
- Success is reported only after COMMIT returned. A connection failure during COMMIT raises `CommitOutcomeUnknown`:
  the change may or may not be stored, NOTHING here retries it, and `reconcile` is the read-only way to look.
- No transaction is open while a strategy is evaluated: callers evaluate first and call this with the result.

FAIL CLOSED: a missing stream or policy, a payload that does not verify, a stored log that does not replay, a counter
that does not match the history, rows that disagree with each other: all raise and change nothing. Nothing is repaired.

REVISIONS: a signal may return to earlier content (A, B, A): every revision is its own immutable row, told apart
by `revision_no`, and fingerprints may repeat. Content equal to the CURRENT content is a duplicate; content that
differs from the current one is a genuine later revision, even if an older revision had it. The pure lifecycle
still refuses a revision whose decision time is older than the current one (stale). Because the key includes the
event time, re-presenting A at the SAME trusted time as an earlier A with the SAME operation_id is a replay of
that earlier event; use a new
`operation_id` for a deliberate second attempt.

IDEMPOTENCY: every operation has a deterministic key (`persistence_codec.operation_key`). Repeating an operation whose
event is already stored returns that event with `replayed=True` instead of appending a second one. A stored event that
carries the key but differs in stream, signal, time, content or payload is an `OperationConflict`.
`persistence_codec.operation_key` covers a caller-chosen `operation_id`; it cannot be recomputed from a stored row, so
the repository does not verify stored keys, only the uniqueness the database enforces.

LIMITS: PostgreSQL behaviour of this module is verified only by tests/test_signal_repository.py::TestPostgres in CI;
locally the transaction logic runs on SQLite with the PostgreSQL-only statements skipped (see `_SUPPORTED`).
"""
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from enum import StrEnum

from sqlalchemy import Engine, func, select, text
from sqlalchemy.exc import DBAPIError, InterfaceError, OperationalError
from sqlalchemy.orm import Session

from tradeplat.core.timeframes import Timeframe
from tradeplat.db import (
    LifecyclePolicyRow,
    SignalLifecycleEventRow,
    SignalPolicyChangeRow,
    SignalRevisionRow,
    SignalRow,
    SignalStreamRow,
)
from tradeplat.strategies.contract import Signal
from tradeplat.strategies.errors import LifecycleError, PayloadError
from tradeplat.strategies.lifecycle import (
    EventKind,
    Group,
    LifecycleEvent,
    LifecyclePolicy,
    expire_due,
    invalidate,
    submit,
    validate_log,
)
from tradeplat.strategies.persistence_codec import (
    SCHEMA,
    operation_key,
    operation_key_of,
    payload_sha256,
    signal_to_canonical,
    verify_payload,
)

LOCK_TIMEOUT_MS = 5_000
STATEMENT_TIMEOUT_MS = 10_000
IDLE_IN_TRANSACTION_TIMEOUT_MS = 15_000
_LOCK_NOT_AVAILABLE = "55P03"
_SUPPORTED = ("postgresql",)  # tests add "sqlite" to exercise the logic offline; production never does
_WITH_POLICY = (EventKind.ACCEPTED, EventKind.SUPPRESSED_COOLDOWN)
_TERMINAL = (EventKind.INVALIDATED, EventKind.EXPIRED)
_CARRIES_SIGNAL = (EventKind.ACCEPTED, EventKind.REVISED)


class SignalStoreError(RuntimeError):
    """Base class of every refusal of this module."""


class SignalBackendError(SignalStoreError):
    """The database is not PostgreSQL: row locks, timeouts and the trigger set are not available."""


class StreamMissing(SignalStoreError):
    """No signal_streams row for the group. Streams are provisioned deliberately, never created here."""


class PolicyMissing(SignalStoreError):
    """The policy row does not exist. Policies are inserted deliberately, never created here."""


class CorruptHistory(SignalStoreError):
    """Stored rows do not verify or do not agree with each other. Nothing was written."""


class OperationConflict(SignalStoreError):
    """An operation key or change id exists but with different content."""


class LockTimeout(SignalStoreError):
    """The stream stayed locked for LOCK_TIMEOUT_MS. Nothing was written; the caller may try again."""


class CommitOutcomeUnknown(SignalStoreError):
    """The connection failed during COMMIT: the change may or may not be stored. Never retried here."""


class Found(StrEnum):
    FOUND = "FOUND"
    NOT_FOUND = "NOT_FOUND"
    INDETERMINATE = "INDETERMINATE"


@dataclass(frozen=True)
class AppendResult:
    events: tuple[LifecycleEvent, ...]  # what was stored (or was already stored, when replayed)
    replayed: bool = False


@dataclass(frozen=True)
class PolicyChange:
    change_id: str
    change_no: int
    previous_policy_id: int
    new_policy_id: int
    replayed: bool = False


@dataclass(frozen=True)
class Reconciliation:
    """`NOT_FOUND` after a `CommitOutcomeUnknown` is NOT proof that the write will never appear or that repeating it
    is safe: look again, and decide deliberately. Nothing here ever retries."""
    status: Found
    operation_key: str | None = None
    stream_id: int | None = None
    sequence: int | None = None
    kind: str | None = None
    detail: str = ""


# ---------- the transaction (private: the only code that begins, commits or rolls back) ----------

@contextmanager
def _stream_session(engine: Engine, *, read_only: bool = False) -> Iterator[Session]:
    if engine.dialect.name not in _SUPPORTED:
        raise SignalBackendError(f"signal storage needs PostgreSQL, not {engine.dialect.name}")
    postgres = engine.dialect.name == "postgresql"
    bound = engine.execution_options(isolation_level="READ COMMITTED") if postgres else engine
    committing = False
    try:
        with Session(bound) as s, s.begin():
            if postgres:
                if read_only:
                    s.execute(text("SET TRANSACTION READ ONLY"))  # must be the first statement
                s.execute(
                    text("SELECT set_config('lock_timeout', :lock, true), "
                         "set_config('statement_timeout', :stmt, true), "
                         "set_config('idle_in_transaction_session_timeout', :idle, true)"),
                    {"lock": f"{LOCK_TIMEOUT_MS}ms", "stmt": f"{STATEMENT_TIMEOUT_MS}ms",
                     "idle": f"{IDLE_IN_TRANSACTION_TIMEOUT_MS}ms"})
            yield s
            s.flush()
            committing = True  # leaving the block now sends COMMIT
    except DBAPIError as exc:
        if committing and (exc.connection_invalidated or isinstance(exc, (OperationalError, InterfaceError))):
            raise CommitOutcomeUnknown("the database failed during COMMIT: outcome unknown, not retried") from exc
        if isinstance(exc, OperationalError) and getattr(exc.orig, "sqlstate", None) == _LOCK_NOT_AVAILABLE:
            raise LockTimeout("the signal stream stayed locked: nothing was written") from exc
        raise


# ---------- loading and verifying the stored history ----------

@dataclass(frozen=True)
class _Log:
    stream: SignalStreamRow
    group: Group
    events: tuple[LifecycleEvent, ...]
    revisions: dict[tuple[str, int], SignalRevisionRow]


def _group_of(stream: SignalStreamRow) -> Group:
    try:
        return (stream.strategy_id, stream.exchange, stream.symbol, Timeframe(stream.timeframe))
    except ValueError as exc:
        raise CorruptHistory(f"stream {stream.stream_id} has an unknown timeframe") from exc


def _find_stream(s: Session, group: Group, *, lock: bool) -> SignalStreamRow:
    query = select(SignalStreamRow).where(
        SignalStreamRow.strategy_id == group[0], SignalStreamRow.exchange == group[1],
        SignalStreamRow.symbol == group[2], SignalStreamRow.timeframe == group[3].value)
    row = s.scalar((query.with_for_update() if lock else query).execution_options(populate_existing=True))
    if row is None:
        raise StreamMissing(f"no signal stream for {group[0]}/{group[1]}/{group[2]}/{group[3].value}")
    return row


def _policy(s: Session, policy_id: int) -> LifecyclePolicy:
    row = s.scalar(select(LifecyclePolicyRow).where(LifecyclePolicyRow.policy_id == policy_id)
                   .execution_options(populate_existing=True))
    if row is None:
        raise PolicyMissing(f"no lifecycle policy {policy_id}")
    try:
        policy = LifecyclePolicy.from_canonical(row.canonical_text)
    except LifecycleError as exc:
        raise CorruptHistory(f"policy {policy_id} does not parse: {exc}") from exc
    if (policy.version, policy.cooldown_bars, policy.max_active, policy.policy_hash) != (
            row.version, row.cooldown_bars, row.max_active, row.policy_hash):
        raise CorruptHistory(f"policy {policy_id} columns disagree with its canonical text")
    return policy


def _load(s: Session, stream: SignalStreamRow) -> _Log:
    """Read the whole log of a (locked) stream and verify it end to end. Raises CorruptHistory on any disagreement."""
    group = _group_of(stream)
    sid = stream.stream_id
    rows = s.scalars(select(SignalLifecycleEventRow).where(SignalLifecycleEventRow.stream_id == sid)
                     .order_by(SignalLifecycleEventRow.sequence).execution_options(populate_existing=True)).all()
    signals = {r.signal_id: r for r in s.scalars(select(SignalRow).where(SignalRow.stream_id == sid)
                                                 .execution_options(populate_existing=True))}
    revisions = {(r.signal_id, r.revision_no): r for r in s.scalars(
        select(SignalRevisionRow).join(SignalRow, SignalRow.signal_id == SignalRevisionRow.signal_id)
        .where(SignalRow.stream_id == sid).execution_options(populate_existing=True))}
    events: list[LifecycleEvent] = []
    try:
        for row in rows:
            kind = EventKind(row.kind)
            signal: Signal | None = None
            if kind in _CARRIES_SIGNAL:
                rev = revisions.get((row.signal_id, -1 if row.revision_no is None else row.revision_no))
                if rev is None or row.content_fingerprint is None:
                    raise CorruptHistory(f"event {row.sequence} has no stored revision")
                if rev.payload_schema != SCHEMA or rev.content_fingerprint != row.content_fingerprint:
                    raise CorruptHistory(f"revision of event {row.sequence} disagrees with the event")
                signal = verify_payload(rev.payload_text, sha256=rev.payload_sha256, signal_id=row.signal_id,
                                        content_fingerprint=row.content_fingerprint)
            events.append(LifecycleEvent(
                row.sequence, kind, row.signal_id, *group, row.event_time_ms, row.content_fingerprint,
                row.expires_at_ms, row.evidence_available_at_ms, row.detail, signal))
        log = tuple(events)
        validate_log(log)
    except (LifecycleError, PayloadError, ValueError) as exc:
        raise CorruptHistory(f"stream {sid} history does not verify: {exc}") from exc
    if stream.next_sequence != len(log):
        raise CorruptHistory(f"stream {sid}: next_sequence {stream.next_sequence} but {len(log)} events stored")
    _check_rows_agree(rows, signals, revisions)
    return _Log(stream, group, log, revisions)


def _check_rows_agree(rows: Sequence[SignalLifecycleEventRow], signals: dict[str, SignalRow],
                      revisions: dict[tuple[str, int], SignalRevisionRow]) -> None:
    accepted = {r.signal_id: r for r in rows if r.kind == EventKind.ACCEPTED.value}
    if set(accepted) != set(signals):
        raise CorruptHistory("the stored signals are not exactly the accepted events")
    for sid, event in accepted.items():
        sig = signals[sid]
        if (sig.accepted_sequence, sig.accepted_at_ms, sig.original_expires_at_ms, sig.policy_id) != (
                event.sequence, event.event_time_ms, event.expires_at_ms, event.policy_id):
            raise CorruptHistory(f"signal {sid} disagrees with its acceptance event")
    expected: dict[str, list[int]] = {}
    for r in rows:
        if r.kind in (EventKind.ACCEPTED.value, EventKind.REVISED.value) and r.revision_no is not None:
            expected.setdefault(r.signal_id, []).append(r.revision_no)
    stored: dict[str, list[int]] = {}
    for sid, no in sorted(revisions):
        stored.setdefault(sid, []).append(no)
    if any(nos != list(range(len(nos))) for nos in expected.values()) or expected != stored:
        raise CorruptHistory("stored revisions are not exactly the revisions recorded by events")


# ---------- writing ----------

def _write(s: Session, log: _Log, new: Sequence[LifecycleEvent], keys: Sequence[str]) -> None:
    stream = log.stream
    seen = list(log.events)
    for event, key in zip(new, keys, strict=True):
        revision_no: int | None = None
        if event.signal is not None:
            revision_no = sum(1 for e in seen if e.signal_id == event.signal_id and e.kind in _CARRIES_SIGNAL)
            payload = signal_to_canonical(event.signal)
            if event.kind is EventKind.ACCEPTED:
                sig = event.signal
                s.add(SignalRow(
                    signal_id=sig.signal_id, stream_id=stream.stream_id, strategy_version=sig.strategy_version,
                    config_hash=sig.config_hash, logical_key=sig.logical_key, direction=sig.direction.value,
                    decision_time_ms=sig.decision_time_ms, accepted_sequence=event.sequence,
                    accepted_at_ms=event.event_time_ms, original_expires_at_ms=_need(event.expires_at_ms),
                    policy_id=stream.policy_id))
                s.flush()
            s.add(SignalRevisionRow(
                signal_id=event.signal_id, revision_no=revision_no,
                content_fingerprint=_need(event.content_fingerprint),
                payload_schema=SCHEMA, payload_text=payload, payload_sha256=payload_sha256(payload),
                decision_time_ms=event.signal.decision_time_ms))
            s.flush()
        s.add(SignalLifecycleEventRow(
            stream_id=stream.stream_id, sequence=event.sequence, operation_key=key, kind=event.kind.value,
            signal_id=event.signal_id,
            known_signal_id=None if event.kind is EventKind.SUPPRESSED_COOLDOWN else event.signal_id,
            revision_no=revision_no, event_time_ms=event.event_time_ms, content_fingerprint=event.content_fingerprint,
            expires_at_ms=event.expires_at_ms, evidence_available_at_ms=event.evidence_available_at_ms,
            detail=event.detail, policy_id=stream.policy_id if event.kind in _WITH_POLICY else None,
            terminal=1 if event.kind in _TERMINAL else None))
        s.flush()
        seen.append(event)
    stream.next_sequence = len(seen)
    stream.updated_at = func.now()
    s.flush()


def _need[T](value: T | None) -> T:
    if value is None:
        raise CorruptHistory("a required value is missing")
    return value


def _existing(s: Session, log: _Log, keys: Sequence[str]) -> SignalLifecycleEventRow | None:
    return s.scalar(select(SignalLifecycleEventRow).where(SignalLifecycleEventRow.operation_key.in_(list(keys)))
                    .execution_options(populate_existing=True))


def _replay(log: _Log, row: SignalLifecycleEventRow, *, signal_id: str, at_ms: int, fingerprint: str | None,
            payload_hash: str | None = None) -> AppendResult:
    """The operation is already stored: return that event, or refuse if the key belongs to something different."""
    if (row.stream_id, row.signal_id, row.event_time_ms, row.content_fingerprint) != (
            log.stream.stream_id, signal_id, at_ms, fingerprint):
        raise OperationConflict("the operation key is already used by a different event")
    if payload_hash is not None and row.revision_no is not None:
        stored = log.revisions.get((row.signal_id, row.revision_no))
        if stored is None or stored.payload_sha256 != payload_hash:
            raise OperationConflict("the operation key is already used with a different payload")
    return AppendResult((log.events[row.sequence],), replayed=True)


def _check_text(name: str, value: str, limit: int) -> None:
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise ValueError(f"{name} must be a non-blank string of at most {limit} characters")


# ---------- public operations ----------

def submit_keys(signal: Signal, at_ms: int, operation_id: str = "") -> tuple[str, ...]:
    """Every key `submit_signal` might have stored for this operation (the outcome decides the event kind). Use them
    with `reconcile` after a `CommitOutcomeUnknown`."""
    group: Group = (signal.strategy_id, signal.exchange, signal.symbol, signal.timeframe)
    return tuple(operation_key(kind, group, signal.signal_id, at_ms, content_fingerprint=signal.content_fingerprint,
                               operation_id=operation_id)
                 for kind in (EventKind.ACCEPTED, EventKind.REVISED, EventKind.SUPPRESSED_DUPLICATE,
                              EventKind.SUPPRESSED_COOLDOWN))


def submit_signal(engine: Engine, signal: Signal, at_ms: int, *, operation_id: str = "") -> AppendResult:
    """Record presenting `signal` at the trusted time `at_ms`: ACCEPTED, REVISED or a suppression, decided by the pure
    lifecycle under the stream lock. Repeating the same operation returns the stored event with `replayed=True`."""
    if not isinstance(signal, Signal):
        raise TypeError("signal must be a Signal")
    group: Group = (signal.strategy_id, signal.exchange, signal.symbol, signal.timeframe)
    keys = submit_keys(signal, at_ms, operation_id)  # validates at_ms and operation_id before any database access
    payload_hash = payload_sha256(signal_to_canonical(signal))
    with _stream_session(engine) as s:
        stream = _find_stream(s, group, lock=True)
        log = _load(s, stream)
        row = _existing(s, log, keys)
        if row is not None:
            return _replay(log, row, signal_id=signal.signal_id, at_ms=at_ms,
                           fingerprint=signal.content_fingerprint, payload_hash=payload_hash)
        event = submit(log.events, signal, at_ms, _policy(s, stream.policy_id))
        key = operation_key_of(event, operation_id)
        if key not in keys:
            raise CorruptHistory("the lifecycle produced an event this operation cannot account for")
        _write(s, log, (event,), (key,))
    return AppendResult((event,))


def invalidate_signal(engine: Engine, group: Group, signal_id: str, at_ms: int, evidence_available_at_ms: int,
                      reason: str, *, operation_id: str = "") -> AppendResult:
    """Terminate an active signal with evidence that was available by `at_ms`. Idempotent per operation key."""
    _check_text("reason", reason, 500)
    key = operation_key(EventKind.INVALIDATED, group, signal_id, at_ms,
                        evidence_available_at_ms=evidence_available_at_ms, operation_id=operation_id)
    with _stream_session(engine) as s:
        stream = _find_stream(s, group, lock=True)
        log = _load(s, stream)
        row = _existing(s, log, (key,))
        if row is not None:
            return _replay(log, row, signal_id=signal_id, at_ms=at_ms, fingerprint=None)
        event = invalidate(log.events, signal_id, at_ms, evidence_available_at_ms, reason)
        _write(s, log, (event,), (key,))
    return AppendResult((event,))


def expire_keys(group: Group, signal_id: str, content_fingerprint: str, at_ms: int,
                operation_id: str = "") -> tuple[str, ...]:
    return (operation_key(EventKind.EXPIRED, group, signal_id, at_ms, content_fingerprint=content_fingerprint,
                          operation_id=operation_id),)


def expire_due_signals(engine: Engine, group: Group, at_ms: int, *, operation_id: str = "") -> AppendResult:
    """Append EXPIRED for every signal of the stream past its original expiry at `at_ms`, all in one transaction.
    Nothing due gives an empty result; repeating the call after it succeeded therefore appends nothing."""
    with _stream_session(engine) as s:
        stream = _find_stream(s, group, lock=True)
        log = _load(s, stream)
        events = expire_due(log.events, at_ms)
        keys = tuple(operation_key_of(e, operation_id) for e in events)
        if events:
            _write(s, log, events, keys)
    return AppendResult(events)


def change_policy(engine: Engine, group: Group, new_policy_hash: str, *, change_id: str, actor: str,
                  reason: str) -> PolicyChange:
    """Point the stream at another EXISTING, verified policy, with an audit row written in the same transaction.
    `change_id` is the caller's idempotency identity: repeating it returns the stored change."""
    _check_text("change_id", change_id, 64)
    _check_text("actor", actor, 64)
    _check_text("reason", reason, 500)
    with _stream_session(engine) as s:
        stream = _find_stream(s, group, lock=True)
        _load(s, stream)  # a policy change on top of a history that does not verify would hide the damage
        new_row = s.scalar(select(LifecyclePolicyRow).where(LifecyclePolicyRow.policy_hash == new_policy_hash)
                           .execution_options(populate_existing=True))
        if new_row is None:
            raise PolicyMissing("the new policy does not exist")
        new_id = new_row.policy_id  # plain values: the session is closed when this function returns
        _policy(s, new_id)  # verified: parses, columns and hash agree
        done = s.scalar(select(SignalPolicyChangeRow).where(SignalPolicyChangeRow.change_id == change_id)
                        .execution_options(populate_existing=True))
        if done is not None:
            if (done.stream_id, done.new_policy_id, done.actor, done.reason) != (
                    stream.stream_id, new_id, actor, reason):
                raise OperationConflict("the change id is already used by a different policy change")
            return PolicyChange(change_id, done.change_no, done.previous_policy_id, done.new_policy_id, True)
        if new_id == stream.policy_id:
            raise ValueError("the stream already uses that policy")
        number, previous = stream.policy_change_count + 1, stream.policy_id
        s.add(SignalPolicyChangeRow(change_id=change_id, stream_id=stream.stream_id, change_no=number,
                                    previous_policy_id=previous, new_policy_id=new_id, actor=actor, reason=reason))
        s.flush()  # the audit row must exist before the stream update (the trigger checks it)
        stream.policy_id, stream.policy_change_count = new_id, number
        stream.updated_at = func.now()
        s.flush()
    return PolicyChange(change_id, number, previous, new_id)


def read_log(engine: Engine, group: Group) -> tuple[LifecycleEvent, ...]:
    """The verified stored history of a stream, read-only. Raises like a write would if anything does not verify."""
    with _stream_session(engine, read_only=True) as s:
        return _load(s, _find_stream(s, group, lock=False)).events


def reconcile(engine: Engine, keys: Sequence[str]) -> Reconciliation:
    """Read-only: is an event with one of these operation keys stored? Never writes and never retries.

    FOUND: stored, and its stream history verifies. NOT_FOUND: no such event (see `Reconciliation`: not proof).
    INDETERMINATE: the database could not be read, or the stored history does not verify."""
    wanted = list(keys)
    if not wanted or any(not isinstance(k, str) for k in wanted):
        raise ValueError("keys must be a non-empty sequence of operation keys")
    try:
        with _stream_session(engine, read_only=True) as s:
            row = s.scalar(select(SignalLifecycleEventRow).where(SignalLifecycleEventRow.operation_key.in_(wanted))
                           .order_by(SignalLifecycleEventRow.stream_id, SignalLifecycleEventRow.sequence)
                           .execution_options(populate_existing=True))
            if row is None:
                return Reconciliation(Found.NOT_FOUND)
            stream = s.scalar(select(SignalStreamRow).where(SignalStreamRow.stream_id == row.stream_id)
                              .execution_options(populate_existing=True))
            if stream is None:
                return Reconciliation(Found.INDETERMINATE, detail="the event's stream row is missing")
            try:
                _load(s, stream)
            except CorruptHistory as exc:
                return Reconciliation(Found.INDETERMINATE, row.operation_key, row.stream_id, row.sequence,
                                      row.kind, str(exc))
            return Reconciliation(Found.FOUND, row.operation_key, row.stream_id, row.sequence, row.kind)
    except (DBAPIError, SignalStoreError) as exc:
        if isinstance(exc, SignalBackendError):
            raise
        return Reconciliation(Found.INDETERMINATE, detail=f"{type(exc).__name__}: could not read the database")
