"""A scoped session that owns one permission gate and one HTTP client (M2-C8f-C-C-C-B and -C-C-C-C-B).

What exists: two private builders (offline mock, and the sealed real one of D-038), an exact agreement check between
the compiled policy, the code allowlists and the explicit HTTP policy, ownership of exactly one gate and one client, a
one-request-at-a-time `get_json`, a one-shot cleanup, and a context manager. What does not exist, by design: any way
to pass in a transport that can reach the network, and any way to hand the caller the gate, the client, the seal, the
engine or a flag.

Requests. `get_json` has the client's own signature and return type. The state lock is held only around one pure
transition, never around the client, the gate, the database or a log call. A second request (from another thread, or
re-entrantly from the same one) is refused at once, never blocked. The client does all validation, gate checks, budget
accounting, retries, restriction recording and size limits; the session adds none of them. When the call ends, in any
way, the session reads whether the gate has ended (a plain attribute: lost marker, unknown commit, a failed restriction
save, an unexpected gate error), then completes the state in ONE transition and uses only the decision of that
transition: a response is handed over only if the session was still open, otherwise the call raises
SessionEndedDuringRequest (a reply WAS read, so request_sent is True). A failure re-raises the ORIGINAL exception.
Temporary refusals (restriction, revocation, database outage) leave the session usable; a gate that has ended, any
non-provider exception and any BaseException make it BROKEN for good.

Accounting. A returned response proposes UNKNOWN at cleanup, not SUCCESS: the client does not report whether an earlier
attempt of the same call may have been delivered, so the session cannot call the call clean. A kept marker simply
expires. (Before any real-network use the client must report that history.) A plain ValueError from the client (an
unknown path, a forbidden parameter, an invalid weight) also breaks the session, because it cannot be told from an
internal error; the marker, if one is held, then waits for its expiry.

Closing never waits. Cleanup is claimed exactly once by the pure state machine and runs outside the state lock: close
the client, then ask the gate to finish with the outcome the state machine proposes (an unused session proposes UNKNOWN
and the gate answers NOT_HELD). A close during a request only stops new work: the request's own thread runs the
cleanup after the client call, and after any restriction was recorded, returned. `terminated` means a close was
requested; `cleanup_complete` means the cleanup sequence ended; `finish_status` is the gate's own report and the only
authority on whether a marker was released.
"""
import logging
import threading
from collections.abc import Callable, Collection, Mapping
from types import TracebackType
from typing import TYPE_CHECKING, Any

import httpx

from tradeplat.market_data.network_factory import BudgetModel, FactoryConfig, PolicyBinding, bind_policy
from tradeplat.market_data.network_request_gate import CapabilityRequestGate, GateFinishStatus, _mint_binding_seal
from tradeplat.market_data.network_session_state import (
    AdmissionRefusal,
    BreakReason,
    CleanupDecision,
    Completion,
    SessionPhase,
    begin_request,
    classify_exception,
    complete_request,
    new_state,
    request_close,
)
from tradeplat.market_data.providers.base import (
    GateOutcome,
    ProviderError,
    ProviderGateUnavailable,
    RestrictionKind,
    RetryAfter,
)
from tradeplat.market_data.providers.http import HttpPolicy, JsonResponse, Transport

if TYPE_CHECKING:  # the engine is only handed to the gate; nothing here imports a database library when it runs
    from sqlalchemy import Engine

log = logging.getLogger(__name__)

_BUILD = object()  # the private construction stamp: no caller can hold it
_TERMINAL = "the session is closed or broken"
_BUSY = "a request is already running"
_ENDED = (SessionPhase.CLOSING, SessionPhase.CLOSED, SessionPhase.BROKEN)


class SessionConfigError(ValueError):
    """The session inputs disagree with each other or with the compiled policy. Fixed text, nothing is built."""


class SessionRefused(ProviderGateUnavailable):
    """The session cannot take this call. Fixed text, and nothing was sent."""

    def __init__(self, text: str = _TERMINAL) -> None:
        super().__init__(text, request_sent=False)


class SessionBusy(SessionRefused):
    """Another request is running (on another thread, or this one calling again from inside the request)."""

    def __init__(self) -> None:
        super().__init__(_BUSY)


class SessionClosed(SessionRefused):
    """The session is closing, closed or broken."""

    def __init__(self) -> None:
        super().__init__(_TERMINAL)


class SessionEndedDuringRequest(ProviderError):
    """A response was read, but the session ended before it could be handed over, so it is withheld. A reply WAS read,
    so this is never a proven-unsent error."""

    def __init__(self) -> None:
        super().__init__("the session ended while the request was running: the result was withheld", request_sent=True)


def _one(_query: Mapping[str, str]) -> int:
    return 1


Weights = Mapping[str, Callable[[Mapping[str, str]], int]]


def _checked(weigh: Callable[[Mapping[str, str]], int]) -> Callable[[Mapping[str, str]], int]:
    """A caller weight is never run at construction. When the client runs it, a result that is not a plain
    positive whole number (a bool, a float, text, zero, a negative) stops the call before the gate is asked and
    before any send."""
    def weight(query: Mapping[str, str]) -> int:
        value = weigh(query)
        if type(value) is not int or value <= 0:
            raise ValueError("an endpoint weight must be a positive whole number")
        return value
    return weight


def _agree(binding: PolicyBinding, config: FactoryConfig, http: HttpPolicy, endpoints: Weights) -> dict[str, Any]:
    """Exact agreement between everything the caller supplied. Returns the endpoint weights the client will use."""
    if tuple(sorted(endpoints)) != binding.endpoints:
        raise SessionConfigError("the endpoint weights do not cover exactly the policy endpoints")
    if any(not callable(f) for f in endpoints.values()):
        raise SessionConfigError("every endpoint weight must be a function")
    if http.weight_budget_per_min != binding.budget_per_min:
        raise SessionConfigError("the HTTP budget differs from the compiled policy")
    if abs(http.connect_timeout_s * 1000 - binding.connect_timeout_ms) > 1e-6:
        raise SessionConfigError("the connect timeout differs from the compiled policy")
    if abs(http.read_timeout_s * 1000 - binding.request_timeout_ms) > 1e-6:
        raise SessionConfigError("the read timeout differs from the compiled policy")
    if http.max_body_bytes != binding.max_body_bytes:
        raise SessionConfigError("the body-size limit differs from the compiled policy")
    if config.budget_model is BudgetModel.WEIGHTED_REQUEST:
        return {path: _checked(weigh) for path, weigh in endpoints.items()}
    return {path: _one for path in endpoints}  # REQUEST_COUNT: one request is one unit; no caller function is run


class NetworkSession:
    """Owns one gate and one client. Built only by `_open_mock_session`. There is no request method yet."""

    __slots__ = ("_gate", "_transport", "_state", "_lock", "_cleanup_complete", "_finish_status")

    def __init__(self, stamp: object, gate: CapabilityRequestGate, transport: Transport) -> None:
        if stamp is not _BUILD:
            raise TypeError("a session is built only by the private builder")
        self._gate = gate
        self._transport = transport
        self._state = new_state()
        self._lock = threading.Lock()  # held only around one pure transition or one status write, never around I/O
        self._cleanup_complete = False
        self._finish_status = GateFinishStatus.NOT_FINISHED

    @property
    def terminated(self) -> bool:
        """A close (or a break) was requested: no new work. It does NOT mean cleanup has finished."""
        with self._lock:
            return self._state.phase in _ENDED

    @property
    def cleanup_complete(self) -> bool:
        """The cleanup sequence has ended. It does NOT mean the marker was released: read `finish_status`."""
        with self._lock:
            return self._cleanup_complete

    @property
    def finish_status(self) -> GateFinishStatus:
        with self._lock:
            return self._finish_status

    def get_json(self, path: str, params: Mapping[str, str | int] | None = None) -> JsonResponse:
        with self._lock:
            self._state, admission = begin_request(self._state)
        if not admission.admitted:
            raise SessionBusy() if admission.refusal is AdmissionRefusal.BUSY else SessionClosed()
        try:  # the next statement after admission: nothing can leave the request marked busy before this point
            response = self._transport.get_json(path, params)
        except BaseException as exc:
            outcome, reason = classify_exception(exc)
            self._complete(outcome, reason, received=False)
            raise  # the very same exception object: nothing is wrapped, swallowed or replaced
        completion = self._complete(GateOutcome.UNKNOWN, None, received=True)  # see "Accounting" above
        if completion.result_deliverable:
            return response
        raise SessionEndedDuringRequest()

    def _complete(self, outcome: GateOutcome, reason: BreakReason | None, *, received: bool) -> Completion:
        """The one completion path. The gate is asked whether it ended BEFORE the transition, so a terminal gate is
        always seen before a result could be handed over; only the returned decision is used afterwards."""
        if reason is None and self._gate.ended:
            reason = BreakReason.GATE_ENDED
        with self._lock:
            self._state, completion = complete_request(self._state, outcome, reason, response_received=received)
        if completion.cleanup.claimed:
            try:  # the last request out ends the session; a failure here must not replace its result or error
                self._cleanup(completion.cleanup)
            except Exception as exc:  # noqa: BLE001  (a BaseException is not caught: it propagates, chained)
                log.warning("session cleanup failed (%s)", type(exc).__name__)
        return completion

    def close(self) -> None:
        """Idempotent and never waits. Idle: end the session now. A request running elsewhere would end it later."""
        with self._lock:
            self._state, decision = request_close(self._state)
        if decision.claimed:
            self._cleanup(decision)

    def _cleanup(self, decision: CleanupDecision) -> None:
        """Runs once, outside the state lock, for the one caller that claimed it. The gate is always asked to finish,
        even if closing the client fails, and a BaseException is never swallowed (it propagates after the finish)."""
        outcome = GateOutcome.UNKNOWN if decision.finish_outcome is None else decision.finish_outcome
        try:
            try:
                self._transport.close()
            except Exception as exc:  # noqa: BLE001  (class name only: a message could carry a URL)
                log.warning("session client close failed (%s)", type(exc).__name__)
        finally:
            try:
                self._gate.finish(outcome)
            finally:
                status = self._gate.finish_status
                with self._lock:
                    self._finish_status = status
                    self._cleanup_complete = True

    def __enter__(self) -> NetworkSession:
        with self._lock:
            if self._state.phase in _ENDED:
                raise SessionClosed()
        return self

    def __exit__(self, exc_type: type[BaseException] | None, exc: BaseException | None,
                 tb: TracebackType | None) -> None:
        self.close()  # returns None: nothing is swallowed


def _open_sealed_session(config: FactoryConfig, engine: Engine, *, http_policy: HttpPolicy, endpoints: Weights,
                         code_hosts: Collection[str], code_endpoints: Collection[str]) -> NetworkSession:
    """The real-network builder (D-038): no transport can be passed in; the client builds its own behind the seal.
    Its one caller is network_binance. Building sends nothing; the gate checks the database on every request."""
    return _build(config, engine, http_policy, endpoints, None, code_hosts, code_endpoints)


def _open_mock_session(config: FactoryConfig, engine: Engine, *, http_policy: HttpPolicy,
                       endpoints: Weights, mock_transport: Any,
                       code_hosts: Collection[str], code_endpoints: Collection[str]) -> NetworkSession:
    """The offline builder: the transport must be an httpx.MockTransport. No production module may call it (a scan
    keeps that list empty)."""
    if not isinstance(mock_transport, httpx.MockTransport):
        raise SessionConfigError("only an offline mock transport is accepted")
    return _build(config, engine, http_policy, endpoints, mock_transport, code_hosts, code_endpoints)


def _build(config: FactoryConfig, engine: Engine, http_policy: HttpPolicy, endpoints: Weights,
           transport_override: Any, code_hosts: Collection[str], code_endpoints: Collection[str]) -> NetworkSession:
    """Every input is checked before the gate exists; nothing here touches the database, and no marker exists until a
    request is first checked."""
    if not isinstance(http_policy, HttpPolicy):
        raise SessionConfigError("an explicit HttpPolicy is required")
    if not isinstance(endpoints, Mapping) or not endpoints:
        raise SessionConfigError("the endpoint weights must be a non-empty mapping")
    binding = bind_policy(config, code_hosts, code_endpoints)  # capability, policy, host and endpoint agreement
    weights = _agree(binding, config, http_policy, endpoints)
    gate = CapabilityRequestGate(engine, config.capability, config.policy, config.expected_deployment,
                                 deadline_s=http_policy.deadline_s)  # no I/O here; the deadline is the client's
    seal = _mint_binding_seal(gate, binding, http_policy)
    transport = Transport(f"https://{binding.host}", allowed_hosts=frozenset({binding.host}), endpoints=weights,
                          policy=http_policy, http_transport=transport_override, gate=gate, _binding_seal=seal)
    return NetworkSession(_BUILD, gate, transport)


# --- the notification stream (D-040) ---

STREAM_DEADLINE_S = 30.0  # the marker then lives 60 s; the holder must call check() more often than that


class StreamPermit:
    """Permission for one notification stream: the same database gate, asked before every connection and again and
    again while it is open. A revocation or a restriction raises from check(), and the caller must disconnect."""

    def __init__(self, gate: CapabilityRequestGate, host: str, path: str, dial: Callable[[str], Any]) -> None:
        self._gate, self._host, self._path, self._dial = gate, host, path, dial

    def check(self) -> None:
        self._gate.check(self._path)

    def connect(self, query: str) -> Any:
        self.check()  # before any DNS lookup or socket
        return self._dial(f"wss://{self._host}{self._path}?{query}")

    def record(self, kind: RestrictionKind, http_status: int, retry_after: RetryAfter) -> None:
        self._gate.record(kind, http_status, retry_after)

    def finish(self, outcome: GateOutcome) -> None:
        self._gate.finish(outcome)


def _open_stream_permit(config: FactoryConfig, engine: Engine, *, path: str, dial: Callable[[str], Any],
                        code_hosts: Collection[str], code_endpoints: Collection[str]) -> StreamPermit:
    """Its one caller is network_binance. Building touches neither the database nor the network."""
    binding = bind_policy(config, code_hosts, code_endpoints)
    gate = CapabilityRequestGate(engine, config.capability, config.policy, config.expected_deployment,
                                 deadline_s=STREAM_DEADLINE_S)
    return StreamPermit(gate, binding.host, path, dial)
