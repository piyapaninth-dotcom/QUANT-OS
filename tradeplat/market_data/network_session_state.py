"""The pure lifecycle state machine of a future scoped request session (M2-C8f-C-C-B-B).

Pure means: no I/O, no clock, no lock, no thread, no wait, and no import of any database, HTTP, gate, seal or factory
code. A state is a frozen record; every transition is a function that takes a state and returns a NEW state plus a
decision, and a refused transition returns the SAME state object. A later controller holds one short lock around one
transition at a time and does the real work (the request, `finish`, closing the client) outside that lock.

What it decides, and nothing else:
  * ONE request at a time: a concurrent or reentrant `begin_request` is refused at once with BUSY, never blocked.
  * After close or break no request starts (TERMINAL), and a request that was running when that happened still
    completes, but its successful result is WITHHELD.
  * Cleanup is claimed exactly once, in the same transition that sees "terminal and no request active", so the party
    that gets `claimed` is the only one allowed to end the session. A close during a request does not claim anything:
    the request that is running claims it when it completes ("last one out").
  * An unknown COMMIT (or any lost or untrusted session) is a BreakReason, never a GateOutcome. A BROKEN session may
    never release anything: its cleanup carries `release_forbidden` and proposes UNKNOWN.
  * `cleanup_claimed` means one party owns cleanup. It does NOT mean the marker was released, and CLOSED does not
    either: whether `finish` or `close` worked is not known here and is recorded by the controller, outside this state.
  * Outcomes combine as UNKNOWN over FAILED over SUCCESS. A session that never completed a request has no outcome and
    proposes UNKNOWN for its cleanup: it never invents a success.
"""
from dataclasses import dataclass, replace
from enum import StrEnum

from tradeplat.market_data.providers.base import GateOutcome, ProviderError


class SessionPhase(StrEnum):
    NEW = "NEW"  # no request was ever admitted
    ACTIVE = "ACTIVE"  # open, idle or running one request
    CLOSING = "CLOSING"  # a close was requested while a request runs: no new request, cleanup is deferred
    CLOSED = "CLOSED"  # terminal, cleanup claimed (NOT proof that anything was released)
    BROKEN = "BROKEN"  # terminal, never revived; may still be finishing one running request


class BreakReason(StrEnum):
    UNKNOWN_COMMIT = "UNKNOWN_COMMIT"  # a database commit whose result is not known
    GATE_ENDED = "GATE_ENDED"  # the permission holder says it will not continue (lost, displaced, broken)
    INTERNAL_ERROR = "INTERNAL_ERROR"  # an unexpected error: the state can no longer be trusted
    CANCELLED = "CANCELLED"  # the running request was cancelled or interrupted


class AdmissionRefusal(StrEnum):
    BUSY = "BUSY"  # a request is already running (concurrent or reentrant)
    TERMINAL = "TERMINAL"  # closing, closed or broken


@dataclass(frozen=True, slots=True)
class SessionState:
    phase: SessionPhase = SessionPhase.NEW
    busy: bool = False
    aggregate: GateOutcome | None = None  # None: no request has completed yet
    cleanup_claimed: bool = False
    broken_reason: BreakReason | None = None

    def __post_init__(self) -> None:
        """An impossible combination cannot be constructed, so no transition can ever leave one behind."""
        terminal = self.phase in (SessionPhase.CLOSED, SessionPhase.BROKEN)
        ok = (isinstance(self.phase, SessionPhase) and isinstance(self.busy, bool)
              and (self.aggregate is None or isinstance(self.aggregate, GateOutcome))
              and isinstance(self.cleanup_claimed, bool)
              and (self.broken_reason is None or isinstance(self.broken_reason, BreakReason))
              and (self.phase is SessionPhase.BROKEN) == (self.broken_reason is not None)
              and not (self.phase is SessionPhase.NEW and (self.busy or self.aggregate is not None))
              and (self.busy or self.phase is not SessionPhase.CLOSING)  # CLOSING exists only while a request runs
              and not (self.busy and self.phase is SessionPhase.CLOSED)  # CLOSED means nothing is running
              and not (self.cleanup_claimed and (self.busy or not terminal))  # a claim: idle and ended
              and (self.cleanup_claimed or self.busy or not terminal))  # an idle ended session always has it
        if not ok:
            raise ValueError("not a possible session state")


@dataclass(frozen=True, slots=True)
class Admission:
    admitted: bool
    refusal: AdmissionRefusal | None = None


@dataclass(frozen=True, slots=True)
class CleanupDecision:
    """claimed: this caller, and only this caller, now owns the end of the session. request_active: a request still
    runs, so nothing may be ended yet. finish_outcome is what to propose to the permission holder; it is None unless
    claimed. It says nothing about whether cleanup will succeed."""
    claimed: bool
    request_active: bool
    aggregate: GateOutcome | None
    release_forbidden: bool
    finish_outcome: GateOutcome | None


@dataclass(frozen=True, slots=True)
class Completion:
    accepted: bool  # False: there was no running request, nothing changed
    result_deliverable: bool  # a successful result may be returned only if nothing terminated the session meanwhile
    cleanup: CleanupDecision


def new_state() -> SessionState:
    return SessionState()


def merge_outcome(previous: GateOutcome | None, current: GateOutcome) -> GateOutcome:
    if not isinstance(current, GateOutcome) or not (previous is None or isinstance(previous, GateOutcome)):
        raise ValueError("outcomes must be GateOutcome values")
    if previous is None:
        return current
    for dominant in (GateOutcome.UNKNOWN, GateOutcome.FAILED):  # UNKNOWN over FAILED over SUCCESS
        if dominant in (previous, current):
            return dominant
    return GateOutcome.SUCCESS


def _no_claim(state: SessionState) -> CleanupDecision:
    return CleanupDecision(False, state.busy, state.aggregate, state.phase is SessionPhase.BROKEN, None)


def _settle(state: SessionState, **changes: object) -> tuple[SessionState, CleanupDecision]:
    """Build the next state and, in the same step, claim cleanup if that state is terminal, idle and not yet claimed.
    One transition, one winner: the claim is part of the state that is returned, never a separate step."""
    fields = {"phase": state.phase, "busy": state.busy, "aggregate": state.aggregate,
              "cleanup_claimed": state.cleanup_claimed, "broken_reason": state.broken_reason, **changes}
    ended = fields["phase"] in (SessionPhase.CLOSED, SessionPhase.BROKEN)
    claim = ended and not fields["busy"] and not fields["cleanup_claimed"]
    if claim:
        fields["cleanup_claimed"] = True
    moved = SessionState(**fields)  # type: ignore[arg-type]
    if not claim:
        return moved, _no_claim(moved)
    broken = moved.phase is SessionPhase.BROKEN
    finish = GateOutcome.UNKNOWN if broken or moved.aggregate is None else moved.aggregate
    return moved, CleanupDecision(True, False, moved.aggregate, broken, finish)


def begin_request(state: SessionState) -> tuple[SessionState, Admission]:
    if state.phase in (SessionPhase.CLOSING, SessionPhase.CLOSED, SessionPhase.BROKEN):
        return state, Admission(False, AdmissionRefusal.TERMINAL)
    if state.busy:
        return state, Admission(False, AdmissionRefusal.BUSY)
    return replace(state, phase=SessionPhase.ACTIVE, busy=True), Admission(True)


def complete_request(state: SessionState, outcome: GateOutcome, break_reason: BreakReason | None = None, *,
                     response_received: bool = False) -> tuple[SessionState, Completion]:
    """The running request ended. An invalid argument raises and changes nothing. A completion with no running request
    is refused and changes nothing. A BROKEN session keeps its phase and its FIRST reason.

    `outcome` is what the session will PROPOSE at cleanup; `response_received` says a response was actually read and may
    be handed to the caller. They are separate: a response can arrive while the outcome stays UNKNOWN (an earlier
    attempt of the same call may have been delivered). A failed request can never claim a response."""
    if not isinstance(outcome, GateOutcome) or not (break_reason is None or isinstance(break_reason, BreakReason)):
        raise ValueError("a GateOutcome and an optional BreakReason are required")
    if not isinstance(response_received, bool) or (response_received and outcome is GateOutcome.FAILED):
        raise ValueError("a response can only be received by a request that did not fail")
    if not state.busy:
        return state, Completion(False, False, _no_claim(state))
    deliverable = state.phase is SessionPhase.ACTIVE and break_reason is None and response_received
    phase, reason = state.phase, state.broken_reason
    if break_reason is not None and phase is not SessionPhase.BROKEN:
        phase, reason = SessionPhase.BROKEN, break_reason
    elif phase is SessionPhase.CLOSING:
        phase = SessionPhase.CLOSED
    moved, cleanup = _settle(state, phase=phase, busy=False, aggregate=merge_outcome(state.aggregate, outcome),
                             broken_reason=reason)
    return moved, Completion(True, deliverable, cleanup)


def request_close(state: SessionState) -> tuple[SessionState, CleanupDecision]:
    """Idempotent and never waits. Idle: close and claim cleanup now. Running: only stop new work; the running request
    claims cleanup when it completes. Already terminal or closing: nothing changes and nothing is claimed twice."""
    if state.phase in (SessionPhase.CLOSING, SessionPhase.CLOSED, SessionPhase.BROKEN):
        return state, _no_claim(state)
    return _settle(state, phase=SessionPhase.CLOSING if state.busy else SessionPhase.CLOSED)


def mark_broken(state: SessionState, reason: BreakReason) -> tuple[SessionState, CleanupDecision]:
    """The session can no longer be trusted. Terminal at once; a running request may still complete. A CLOSED session
    is already ended and stays so; a BROKEN one keeps its first reason."""
    if not isinstance(reason, BreakReason):
        raise ValueError("a BreakReason is required")
    if state.phase in (SessionPhase.CLOSED, SessionPhase.BROKEN):
        return state, _no_claim(state)
    return _settle(state, phase=SessionPhase.BROKEN, broken_reason=reason)


def classify_exception(exc: BaseException) -> tuple[GateOutcome, BreakReason | None]:
    """What an exception from the request runner means. It never inspects the permission holder (the controller does
    that and marks GATE_ENDED itself) and never swallows or rewraps the exception: the caller re-raises the original."""
    if not isinstance(exc, BaseException):
        raise ValueError("an exception is required")
    if isinstance(exc, ProviderError):  # request_sent is the call-level value: False means the whole call sent nothing
        return (GateOutcome.UNKNOWN if exc.request_sent is None else GateOutcome.FAILED), None
    if isinstance(exc, Exception):
        return GateOutcome.UNKNOWN, BreakReason.INTERNAL_ERROR
    return GateOutcome.UNKNOWN, BreakReason.CANCELLED  # KeyboardInterrupt, SystemExit, cancellation, GeneratorExit
