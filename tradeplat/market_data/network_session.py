"""A scoped session that owns one permission gate and one HTTP client (M2-C8f-C-C-C-B). Foundation only.

What exists: a private builder, an exact agreement check between the compiled policy, the code allowlists and the
explicit HTTP policy, ownership of exactly one gate and one client, a one-shot cleanup, and a context manager. What does
not exist, by design: any way to send a request (there is no get_json yet), any way to build a client that can reach the
network, any way to hand the caller the gate, the client, the seal, the engine or a flag. Only a mock transport is
accepted, and the client refuses every other transport on its own as well.

Closing never waits. Cleanup is claimed exactly once by the pure state machine and runs outside the state lock: close
the client, then ask the gate to finish with the outcome the state machine proposes (an unused session proposes UNKNOWN
and the gate answers NOT_HELD). `terminated` means a close was requested; `cleanup_complete` means the cleanup sequence
ended; `finish_status` is the gate's own report and the only authority on whether a marker was released.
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
    CleanupDecision,
    SessionPhase,
    new_state,
    request_close,
)
from tradeplat.market_data.providers.base import GateOutcome, ProviderGateUnavailable
from tradeplat.market_data.providers.http import HttpPolicy, Transport

if TYPE_CHECKING:  # the engine is only handed to the gate; nothing here imports a database library when it runs
    from sqlalchemy import Engine

log = logging.getLogger(__name__)

_BUILD = object()  # the private construction stamp: no caller can hold it
_TERMINAL = "the session is closed or broken"
_ENDED = (SessionPhase.CLOSING, SessionPhase.CLOSED, SessionPhase.BROKEN)


class SessionConfigError(ValueError):
    """The session inputs disagree with each other or with the compiled policy. Fixed text, nothing is built."""


class SessionRefused(ProviderGateUnavailable):
    """The session cannot take this call. Fixed text, and nothing was sent."""

    def __init__(self, text: str = _TERMINAL) -> None:
        super().__init__(text, request_sent=False)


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
                raise SessionRefused()
        return self

    def __exit__(self, exc_type: type[BaseException] | None, exc: BaseException | None,
                 tb: TracebackType | None) -> None:
        self.close()  # returns None: nothing is swallowed


def _open_mock_session(config: FactoryConfig, engine: Engine, *, http_policy: HttpPolicy,
                       endpoints: Weights, mock_transport: Any,
                       code_hosts: Collection[str], code_endpoints: Collection[str]) -> NetworkSession:
    """The only builder, and offline only: the transport must be an httpx.MockTransport. No production module may call
    it (a scan keeps that list empty). Every input is checked before the gate exists; nothing here touches the database,
    and no marker exists until a request is first checked (which this slice cannot do)."""
    if not isinstance(http_policy, HttpPolicy):
        raise SessionConfigError("an explicit HttpPolicy is required")
    if not isinstance(mock_transport, httpx.MockTransport):
        raise SessionConfigError("only an offline mock transport is accepted")
    if not isinstance(endpoints, Mapping) or not endpoints:
        raise SessionConfigError("the endpoint weights must be a non-empty mapping")
    binding = bind_policy(config, code_hosts, code_endpoints)  # capability, policy, host and endpoint agreement
    weights = _agree(binding, config, http_policy, endpoints)
    gate = CapabilityRequestGate(engine, config.capability, config.policy, config.expected_deployment,
                                 deadline_s=http_policy.deadline_s)  # no I/O here; the deadline is the client's
    seal = _mint_binding_seal(gate, binding, http_policy)
    transport = Transport(f"https://{binding.host}", allowed_hosts=frozenset({binding.host}), endpoints=weights,
                          policy=http_policy, http_transport=mock_transport, gate=gate, _binding_seal=seal)
    return NetworkSession(_BUILD, gate, transport)
