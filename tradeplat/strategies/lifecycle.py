"""Signal lifecycle (M4.8): an append-only, pure, deterministic log of what happened to each research signal.

Nothing here reads a clock, a database or the network, and nothing can place an order. Every event carries an explicit
caller-supplied time; the log is a tuple of immutable events with contiguous sequence numbers and non-decreasing times.

Rules (see `submit`, `invalidate`, `expire_due`, `reduce_lifecycle`):
- The first valid signal_id is ACCEPTED and its expiry is ANCHORED to that first acceptance: a later revision (same
  signal_id, different content_fingerprint, e.g. a breakout seen again one candle later or a corrected candle) is
  REVISED and keeps the original expiry; a later proposed expiry is recorded but never applied.
- Same signal_id + same content: SUPPRESSED_DUPLICATE, no new accepted signal. Any resubmission of a terminal
  (INVALIDATED / EXPIRED) id is also SUPPRESSED_DUPLICATE (detail "terminal"): a terminal signal is never reopened.
- A NEW id in a group (strategy, exchange, symbol, timeframe) that already holds `max_active` active signals, or that
  arrives inside `cooldown_bars` of the group's last acceptance, is SUPPRESSED_COOLDOWN. Other groups, and so other
  strategies, are independent. This policy lives here, never in a strategy's evaluate().
- A signal is expired at or after its original expires_at_ms (derived by the reducer even when no EXPIRED event was
  appended). INVALIDATED needs evidence that was available by the event time and an active, unexpired signal.
- No event may be dated before the decision time of the signal it carries, or before the previous event.
- ACCEPTED and REVISED events carry the validated Signal itself (not just a fingerprint). The reducer re-verifies it
  (signal_id and fingerprint are recomputed from the content). The signal_id hashes strategy, version, config, exchange,
  symbol, timeframe, direction and the candle or logical_key, so a revision with the same id cannot change any of them.
  It also checks that the event group matches, the decision time and
  every evidence timestamp not later than the event time, no decision time earlier than the signal it revises, and
  the event's original expiry untouched. A forged or inconsistent payload is rejected.
- Suppression events are AUDIT ONLY: they never change any SignalState, expiry, terminal state or cooldown.
- Replay at T depends only on the VISIBLE prefix: events in log order up to the first one dated after T. A malformed
  event after that point cannot break an earlier replay; an event placed after a future-dated one is invisible even if
  its own time is earlier (the ordering violation is reported by `validate_log`, the full-log integrity check, which
  writers (`submit`, `invalidate`, `expire_due`) run before appending).
"""
import json
from dataclasses import dataclass, replace
from enum import StrEnum

from tradeplat.core.timeframes import Timeframe
from tradeplat.strategies.canonical import canonical_json, sha256_hex
from tradeplat.strategies.contract import Signal
from tradeplat.strategies.errors import InvalidSignal, LifecycleError


class EventKind(StrEnum):
    ACCEPTED = "accepted"
    REVISED = "revised"
    INVALIDATED = "invalidated"
    EXPIRED = "expired"
    SUPPRESSED_DUPLICATE = "suppressed_duplicate"
    SUPPRESSED_COOLDOWN = "suppressed_cooldown"


class Status(StrEnum):
    ACTIVE = "active"
    INVALIDATED = "invalidated"
    EXPIRED = "expired"


_SUPPRESSED = (EventKind.SUPPRESSED_DUPLICATE, EventKind.SUPPRESSED_COOLDOWN)
Group = tuple[str, str, str, Timeframe]


def _int(value: object, name: str, minimum: int = 0) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise LifecycleError(f"{name} must be an integer >= {minimum}")
    return value


@dataclass(frozen=True)
class LifecycleEvent:
    sequence: int
    kind: EventKind
    signal_id: str
    strategy_id: str
    exchange: str
    symbol: str
    timeframe: Timeframe
    event_time_ms: int
    content_fingerprint: str | None  # the content this event is about (ACCEPTED / REVISED / duplicates)
    expires_at_ms: int | None  # the ORIGINAL anchored expiry (None on suppressions of unknown ids)
    evidence_available_at_ms: int | None = None  # INVALIDATED only
    detail: str = ""
    signal: Signal | None = None  # the validated Signal of an ACCEPTED / REVISED event

    def __post_init__(self) -> None:
        _int(self.sequence, "sequence")
        _int(self.event_time_ms, "event_time_ms")
        if not isinstance(self.kind, EventKind) or not isinstance(self.timeframe, Timeframe):
            raise LifecycleError("kind and timeframe must be enum members")
        for name in ("signal_id", "strategy_id", "exchange", "symbol"):
            if not isinstance(getattr(self, name), str) or not getattr(self, name):
                raise LifecycleError(f"{name} must be a non-empty string")
        if self.expires_at_ms is not None:
            _int(self.expires_at_ms, "expires_at_ms")
        if self.kind in (EventKind.ACCEPTED, EventKind.REVISED) and (
                self.expires_at_ms is None or self.content_fingerprint is None):
            raise LifecycleError(f"{self.kind.value} needs an expiry and a content fingerprint")
        if (self.signal is not None) != (self.kind in (EventKind.ACCEPTED, EventKind.REVISED)):
            raise LifecycleError("exactly the ACCEPTED and REVISED events carry a signal payload")
        if self.signal is not None:
            _check_payload(self)
        if self.kind is EventKind.INVALIDATED:
            if self.evidence_available_at_ms is None:
                raise LifecycleError("INVALIDATED needs the availability time of its evidence")
            if _int(self.evidence_available_at_ms, "evidence_available_at_ms") > self.event_time_ms:
                raise LifecycleError("an invalidation cannot use evidence that is not yet available")
        elif self.evidence_available_at_ms is not None:
            raise LifecycleError("only INVALIDATED carries evidence_available_at_ms")

    @property
    def group(self) -> Group:
        return (self.strategy_id, self.exchange, self.symbol, self.timeframe)


@dataclass(frozen=True)
class LifecyclePolicy:
    """Immutable, versioned lifecycle parameters. `version` and `policy_hash` are for storage and audit: they never
    change a decision, and a recorded history is replayed without any policy (the decisions are already events)."""
    cooldown_bars: int = 0  # bars after the group's last acceptance during which another new id is suppressed
    max_active: int = 1  # concurrently active signals per group
    version: int = 1

    def __post_init__(self) -> None:
        _int(self.cooldown_bars, "cooldown_bars")
        _int(self.max_active, "max_active", 1)
        _int(self.version, "version", 1)

    @property
    def canonical_text(self) -> str:
        return canonical_json({"kind": "lifecycle-policy-v1", "version": self.version,
                               "cooldown_bars": self.cooldown_bars, "max_active": self.max_active})

    @property
    def policy_hash(self) -> str:
        return sha256_hex({"kind": "lifecycle-policy-v1", "version": self.version,
                           "cooldown_bars": self.cooldown_bars, "max_active": self.max_active})

    @classmethod
    def from_canonical(cls, text: str) -> LifecyclePolicy:
        """Strict inverse of `canonical_text`: exact fields, no duplicate keys, canonical bytes only."""
        def no_dupes(pairs: list[tuple[str, object]]) -> dict[str, object]:
            out = dict(pairs)
            if len(out) != len(pairs):
                raise LifecycleError("duplicate key in a policy")
            return out
        def no_float(token: str) -> object:
            raise LifecycleError(f"a policy holds integers only, not {token}")
        try:
            doc = json.loads(text, object_pairs_hook=no_dupes, parse_float=no_float)
        except (TypeError, ValueError) as exc:
            raise LifecycleError(f"not a valid policy: {exc}") from exc
        if not isinstance(doc, dict) or set(doc) != {"kind", "version", "cooldown_bars", "max_active"} \
                or doc["kind"] != "lifecycle-policy-v1":
            raise LifecycleError("not a lifecycle-policy-v1 document")
        policy = cls(cooldown_bars=doc["cooldown_bars"], max_active=doc["max_active"], version=doc["version"])
        if policy.canonical_text != text:
            raise LifecycleError("the policy text is not in canonical form")
        return policy


@dataclass(frozen=True)
class SignalState:
    signal_id: str
    group: Group
    status: Status
    accepted_at_ms: int
    expires_at_ms: int  # the original, never extended
    content_fingerprint: str  # the latest accepted content
    revisions: int
    terminal_at_ms: int | None
    signal: Signal  # the latest accepted content; suppressions never change it


def _check_payload(e: LifecycleEvent) -> None:
    """The payload Signal must verify itself and agree with the event that carries it."""
    sig = e.signal
    if not isinstance(sig, Signal):
        raise LifecycleError("the payload must be a Signal")
    try:
        sig.__post_init__()  # re-verifies signal_id and content_fingerprint, also after any tampering
    except InvalidSignal as exc:
        raise LifecycleError(f"invalid signal payload: {exc}") from exc
    if (sig.signal_id, sig.content_fingerprint) != (e.signal_id, e.content_fingerprint):
        raise LifecycleError("the event does not match its signal payload")
    if (sig.strategy_id, sig.exchange, sig.symbol, sig.timeframe) != e.group:
        raise LifecycleError("the event group does not match its signal payload")
    if sig.decision_time_ms > e.event_time_ms:
        raise LifecycleError("a signal cannot be recorded before its decision time")
    evidence = sig.indicator_evidence + sig.structure_evidence + sig.contradicting_evidence
    if any(x.available_at_ms > e.event_time_ms for x in evidence):
        raise LifecycleError("a signal cannot use evidence that is not yet available at the event time")


def _check_log(events: tuple[LifecycleEvent, ...]) -> None:
    last = 0
    for i, e in enumerate(events):
        if not isinstance(e, LifecycleEvent):
            raise LifecycleError("the log may only hold LifecycleEvent objects")
        if e.sequence != i:
            raise LifecycleError(f"sequence must be contiguous from 0 (got {e.sequence} at position {i})")
        if e.event_time_ms < last:
            raise LifecycleError("event times must not decrease")
        last = e.event_time_ms


def validate_log(events: tuple[LifecycleEvent, ...]) -> None:
    """Full-log integrity: ordering, sequence, types and every transition. Raises LifecycleError."""
    _check_log(events)
    _fold(events, events[-1].event_time_ms if events else 0)


def _visible(events: tuple[LifecycleEvent, ...], as_of_ms: int) -> tuple[LifecycleEvent, ...]:
    """The leading events dated at or before `as_of_ms`, validated on their own; nothing after the first later-dated
    event is read, so a malformed future entry cannot affect a historical replay. An entry that is not a LifecycleEvent
    has no readable time, so it cannot be shown to be in the future and is rejected (fail closed)."""
    out: list[LifecycleEvent] = []
    last = 0
    for e in events:
        if not isinstance(e, LifecycleEvent):
            raise LifecycleError("the log may only hold LifecycleEvent objects")
        if e.event_time_ms > as_of_ms:
            break
        if e.sequence != len(out):
            raise LifecycleError(f"sequence must be contiguous from 0 (got {e.sequence} at position {len(out)})")
        if e.event_time_ms < last:
            raise LifecycleError("event times must not decrease")
        last = e.event_time_ms
        out.append(e)
    return tuple(out)


def reduce_lifecycle(events: tuple[LifecycleEvent, ...], as_of_ms: int) -> tuple[SignalState, ...]:
    """Fold the events visible at `as_of_ms` into per-signal states, in acceptance order, with expiry derived at
    `as_of_ms`. Only the visible prefix is validated and read; a longer log never changes the past."""
    return tuple(_resolve(s, as_of_ms) for s in _fold(events, as_of_ms))


def _fold(events: tuple[LifecycleEvent, ...], as_of_ms: int) -> tuple[SignalState, ...]:
    _int(as_of_ms, "as_of_ms")
    state: dict[str, SignalState] = {}
    for e in _visible(events, as_of_ms):
        cur = state.get(e.signal_id)
        expired = cur is not None and cur.status is Status.ACTIVE and e.event_time_ms >= cur.expires_at_ms
        if e.signal is not None:
            _check_payload(e)
        if e.kind in _SUPPRESSED:
            if e.kind is EventKind.SUPPRESSED_DUPLICATE and cur is None:
                raise LifecycleError(f"duplicate suppression for unknown signal {e.signal_id}")
            continue  # audit only: no state, expiry or cooldown effect
        if e.kind is EventKind.ACCEPTED:
            if cur is not None:
                raise LifecycleError(f"{e.signal_id} is already accepted")
            state[e.signal_id] = SignalState(e.signal_id, e.group, Status.ACTIVE, e.event_time_ms,
                                             _need(e.expires_at_ms), _need(e.content_fingerprint), 0, None,
                                             _need(e.signal))
            continue
        if cur is None:
            raise LifecycleError(f"{e.kind.value} for unknown signal {e.signal_id}")
        if e.kind is EventKind.EXPIRED:
            if cur.status is not Status.ACTIVE or e.event_time_ms < cur.expires_at_ms:
                raise LifecycleError("EXPIRED needs an active signal at or after its original expiry")
            state[e.signal_id] = replace(cur, status=Status.EXPIRED, terminal_at_ms=cur.expires_at_ms)
        elif cur.status is not Status.ACTIVE or expired:
            raise LifecycleError(f"{e.kind.value} cannot reopen or change the terminal signal {e.signal_id}")
        elif e.expires_at_ms != cur.expires_at_ms:
            raise LifecycleError("a revision must keep the original expiry")
        elif e.kind is EventKind.REVISED:
            new = _need(e.signal)
            if e.content_fingerprint == cur.content_fingerprint:
                raise LifecycleError("a revision must change the content")
            if new.decision_time_ms < cur.signal.decision_time_ms:
                raise LifecycleError("a revision cannot be older than the signal it revises")
            state[e.signal_id] = replace(cur, content_fingerprint=_need(e.content_fingerprint),
                                         revisions=cur.revisions + 1, signal=new)
        else:  # INVALIDATED
            state[e.signal_id] = replace(cur, status=Status.INVALIDATED, terminal_at_ms=e.event_time_ms)
    return tuple(state.values())


def _need[T](value: T | None) -> T:
    if value is None:
        raise LifecycleError("missing value")
    return value


def _resolve(s: SignalState, as_of_ms: int) -> SignalState:
    if s.status is Status.ACTIVE and as_of_ms >= s.expires_at_ms:
        return replace(s, status=Status.EXPIRED, terminal_at_ms=s.expires_at_ms)
    return s


def _event(events: tuple[LifecycleEvent, ...], kind: EventKind, group: Group, signal_id: str, at_ms: int,
           **fields: object) -> LifecycleEvent:
    return LifecycleEvent(len(events), kind, signal_id, *group, at_ms, **fields)  # type: ignore[arg-type]


def _guard_time(events: tuple[LifecycleEvent, ...], at_ms: int) -> None:
    validate_log(events)
    if _int(at_ms, "at_ms") < (events[-1].event_time_ms if events else 0):
        raise LifecycleError("a new event cannot be dated before the log's last event")


def submit(events: tuple[LifecycleEvent, ...], signal: Signal, at_ms: int,
           policy: LifecyclePolicy = LifecyclePolicy()) -> LifecycleEvent:
    """The one event that records presenting `signal` at `at_ms`; the caller appends it. Raises when `at_ms` is before
    the signal's own decision time (that would use data not yet available) or the signal is already expired."""
    _guard_time(events, at_ms)
    if at_ms < signal.decision_time_ms:
        raise LifecycleError("a signal cannot be submitted before its decision time")
    group: Group = (signal.strategy_id, signal.exchange, signal.symbol, signal.timeframe)
    states = reduce_lifecycle(events, at_ms)
    known = next((s for s in states if s.signal_id == signal.signal_id), None)
    if known is not None:
        if known.status is not Status.ACTIVE:
            return _event(events, EventKind.SUPPRESSED_DUPLICATE, group, signal.signal_id, at_ms,
                          content_fingerprint=signal.content_fingerprint, expires_at_ms=known.expires_at_ms,
                          detail=f"terminal:{known.status.value}")
        if known.content_fingerprint == signal.content_fingerprint:
            return _event(events, EventKind.SUPPRESSED_DUPLICATE, group, signal.signal_id, at_ms,
                          content_fingerprint=signal.content_fingerprint, expires_at_ms=known.expires_at_ms,
                          detail="identical")
        later = "" if signal.expires_at_ms <= known.expires_at_ms else (
            f"; proposed expiry {signal.expires_at_ms} ignored, original {known.expires_at_ms} kept")
        revised = _event(events, EventKind.REVISED, group, signal.signal_id, at_ms,
                         content_fingerprint=signal.content_fingerprint, expires_at_ms=known.expires_at_ms,
                         detail="content changed" + later, signal=signal)
        _fold(events + (revised,), at_ms)  # the same checks a replay would apply; raises if the revision is invalid
        return revised
    if at_ms >= signal.expires_at_ms:
        raise LifecycleError("the signal is already expired")
    mine = [s for s in states if s.group == group]
    active = [s for s in mine if s.status is Status.ACTIVE]
    last_accept = max((s.accepted_at_ms for s in mine), default=None)
    why = ""
    if len(active) >= policy.max_active:
        why = f"{len(active)} active in the group (max {policy.max_active})"
    elif last_accept is not None and at_ms < last_accept + policy.cooldown_bars * signal.timeframe.duration_ms:
        why = f"inside the {policy.cooldown_bars}-bar cooldown"
    if why:
        return _event(events, EventKind.SUPPRESSED_COOLDOWN, group, signal.signal_id, at_ms,
                      content_fingerprint=signal.content_fingerprint, expires_at_ms=signal.expires_at_ms, detail=why)
    return _event(events, EventKind.ACCEPTED, group, signal.signal_id, at_ms,
                  content_fingerprint=signal.content_fingerprint, expires_at_ms=signal.expires_at_ms, signal=signal)


def invalidate(events: tuple[LifecycleEvent, ...], signal_id: str, at_ms: int, evidence_available_at_ms: int,
               reason: str) -> LifecycleEvent:
    """Terminate an active, unexpired signal. The evidence must have been available by `at_ms` (no backdating)."""
    _guard_time(events, at_ms)
    cur = next((s for s in reduce_lifecycle(events, at_ms) if s.signal_id == signal_id), None)
    if cur is None or cur.status is not Status.ACTIVE:
        raise LifecycleError("only an active, unexpired signal can be invalidated")
    return LifecycleEvent(len(events), EventKind.INVALIDATED, signal_id, *cur.group, at_ms, None, cur.expires_at_ms,
                          evidence_available_at_ms, reason)


def expire_due(events: tuple[LifecycleEvent, ...], at_ms: int) -> tuple[LifecycleEvent, ...]:
    """EXPIRED events for every signal whose original expiry is at or before `at_ms`, ordered by signal_id. They are
    dated `at_ms`, never earlier, so the log never goes backwards; the reducer still reports the true expiry time."""
    _guard_time(events, at_ms)
    due = sorted((s for s in _fold(events, at_ms) if s.status is Status.ACTIVE and s.expires_at_ms <= at_ms),
                 key=lambda s: s.signal_id)
    out: list[LifecycleEvent] = []
    for s in due:
        out.append(LifecycleEvent(len(events) + len(out), EventKind.EXPIRED, s.signal_id, *s.group, at_ms,
                                  s.content_fingerprint, s.expires_at_ms))
    return tuple(out)
