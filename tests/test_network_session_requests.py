"""The request lifecycle of the scoped session (M2-C8f-C-C-C-C-B). Offline only: the real gate object on a fake
PostgreSQL-dialect engine whose check and record are replaced by scripts that set ended/broken exactly as the real gate
does, and an httpx.MockTransport. No database, no network, no sleeps (a request is held "on the wire" by an Event)."""
import dataclasses
import threading

import httpx
import pytest

from tests.test_network_factory import PATHS, config
from tests.test_network_session import HTTP, build
from tradeplat.market_data.network_factory import BudgetModel
from tradeplat.market_data.network_permission_contract import PermissionRefusalCode as Code
from tradeplat.market_data.network_request_gate import CapabilityGateRefused, GateFinishStatus
from tradeplat.market_data.network_session import (
    SessionBusy,
    SessionClosed,
    SessionEndedDuringRequest,
    SessionRefused,
)
from tradeplat.market_data.network_session_state import BreakReason, SessionPhase
from tradeplat.market_data.provider_state import SessionLost
from tradeplat.market_data.providers.base import (
    GateOutcome,
    GeoRestricted,
    MalformedResponse,
    ProviderBanned,
    ProviderGateUnavailable,
    ProviderUnavailable,
    RateLimited,
)
from tradeplat.market_data.providers.http import JsonResponse

FAST = dataclasses.replace(HTTP, max_retries=1, backoff_base_s=0.001, backoff_cap_s=0.001, jitter=0.0,
                           max_budget_wait_s=0.01)
PATH = PATHS[0]
U, F = GateOutcome.UNKNOWN, GateOutcome.FAILED


def ok(_request):
    return httpx.Response(200, json={"ok": "1"})


class Ends:
    """A scripted gate failure that also ends the gate, as the real gate does for these cases."""

    def __init__(self, exc, broken=True):
        self.exc, self.broken = exc, broken


class Hold:
    """A handler that stays 'on the wire' until released."""

    def __init__(self, then=ok):
        self.entered, self.release, self.then = threading.Event(), threading.Event(), then

    def __call__(self, request):
        self.entered.set()
        assert self.release.wait(10)
        return self.then(request)


class Call(threading.Thread):
    def __init__(self, fn):
        super().__init__(daemon=True)
        self.fn, self.result, self.error, self.tid = fn, None, None, None

    def run(self):
        self.tid = threading.get_ident()
        try:
            self.result = self.fn()
        except BaseException as exc:  # noqa: BLE001  (the test inspects exactly what the call raised)
            self.error = exc

    def finish(self):
        self.join(10)
        assert not self.is_alive()
        return self


class Rig:
    def __init__(self, handler=ok, *, http=FAST, cfg=None, endpoints=None, checks=()):
        self.log, self.checks, self.records, self.finishes, self.closes = [], list(checks), [], [], []
        self.finish_raises = self.record_raises = None

        def wrapped(request):
            self.log.append("send")
            return handler(request)
        self.session = build(cfg, http=http, endpoints=endpoints, mock=httpx.MockTransport(wrapped))
        self.gate, self.transport = self.session._gate, self.session._transport
        real_finish, real_close = self.gate.finish, self.transport.close

        def finish(outcome):
            self.log.append("finish")
            self.finishes.append((outcome, threading.get_ident()))
            if self.finish_raises is not None:
                raise self.finish_raises
            real_finish(outcome)

        def close():
            self.log.append("client-close")
            self.closes.append(threading.get_ident())
            real_close()
        self.gate.check, self.gate.record = self._check, self._record
        self.gate.finish, self.transport.close = finish, close

    def _check(self, path):
        self.log.append("check")
        step = self.checks.pop(0) if self.checks else None
        if isinstance(step, Ends):
            self.gate._ended = True
            self.gate._broken = self.gate._broken or step.broken
            raise step.exc
        if step is not None:
            raise step

    def _record(self, kind, status, retry_after):
        self.log.append("record")
        self.records.append((kind.name, status))
        if self.record_raises is not None:
            self.gate._ended = self.gate._broken = True
            raise self.record_raises

    def get(self, path=PATH, params=None):
        return self.session.get_json(path, params)

    @property
    def state(self):
        return self.session._state


def broken_with(rig, reason):
    assert rig.state.phase is SessionPhase.BROKEN and rig.state.broken_reason is reason
    assert rig.state.cleanup_claimed and not rig.state.busy and rig.session.cleanup_complete
    assert rig.finishes and rig.finishes[-1][0] is U and len(rig.finishes) == 1  # never a releasing outcome
    with pytest.raises(SessionClosed):
        rig.get()


# ---------- successful requests ----------

def test_a_first_request_returns_the_clients_own_response_type_and_leaves_the_session_open():
    rig = Rig()
    response = rig.get(PATH, {"a": 1})
    assert isinstance(response, JsonResponse) and response.data == {"ok": "1"} and response.status == 200
    assert rig.log == ["check", "send"] and rig.finishes == [] and rig.closes == []  # nothing ends during work
    assert rig.state.phase is SessionPhase.ACTIVE and not rig.state.busy and not rig.session.terminated
    assert {f.name for f in dataclasses.fields(response)} == {"data", "status", "used_weight_1m", "elapsed_s"}


def test_several_sequential_requests_share_one_client_and_a_success_proposes_unknown_not_success():
    rig = Rig()
    for _ in range(3):
        assert rig.get().status == 200
    assert rig.log == ["check", "send"] * 3 and rig.state.aggregate is U  # no clean SUCCESS is ever claimed
    rig.session.close()
    assert rig.finishes == [(U, threading.get_ident())] and rig.session.finish_status is GateFinishStatus.NOT_HELD
    assert rig.log[-2:] == ["client-close", "finish"]


def test_the_local_weight_budget_is_shared_across_requests_and_its_refusal_is_a_failure_that_sent_nothing():
    rig = Rig(cfg=config(budget_model=BudgetModel.WEIGHTED_REQUEST), endpoints={PATH: lambda q: 10})
    assert rig.get().status == 200
    with pytest.raises(RateLimited) as caught:
        rig.get()
    assert caught.value.request_sent is False and caught.value.proven_unsent and rig.log.count("send") == 1
    assert rig.state.phase is SessionPhase.ACTIVE and not rig.state.busy  # a local refusal does not break the session


# ---------- concurrency ----------

def test_a_second_request_while_one_runs_is_refused_at_once_and_the_first_still_completes():
    hold = Hold()
    rig = Rig(hold)
    first = Call(rig.get)
    first.start()
    assert hold.entered.wait(10)
    with pytest.raises(SessionBusy) as caught:
        rig.get()
    assert str(caught.value) == "a request is already running"
    assert caught.value.request_sent is False and caught.value.proven_unsent
    assert isinstance(caught.value, SessionRefused)
    assert rig.log.count("send") == 1 and rig.state.busy  # the refusal started nothing and changed nothing
    hold.release.set()
    assert first.finish().error is None and first.result.status == 200 and not rig.state.busy


def test_many_threads_calling_at_once_get_exactly_one_request_and_the_rest_are_refused():
    hold = Hold()
    rig = Rig(hold)
    first = Call(rig.get)
    first.start()
    assert hold.entered.wait(10)
    others = [Call(rig.get) for _ in range(7)]
    for t in others:
        t.start()
    for t in others:
        assert isinstance(t.finish().error, SessionBusy)
    hold.release.set()
    assert first.finish().error is None and rig.log.count("send") == 1 and rig.log.count("check") == 1


def test_a_reentrant_call_from_a_weight_function_is_refused_at_once_and_does_not_break_the_session():
    seen = []
    holder = {}

    def weight(_q):
        if not seen:
            seen.append(1)
            holder["rig"].get()  # the same thread calls again from inside the running request
        return 3
    rig = Rig(cfg=config(budget_model=BudgetModel.WEIGHTED_REQUEST), endpoints={PATH: weight})
    holder["rig"] = rig
    with pytest.raises(SessionBusy):
        rig.get()
    assert rig.state.phase is SessionPhase.ACTIVE and not rig.state.busy and rig.log == []  # nothing was asked or sent
    assert rig.get().status == 200


def test_a_reentrant_call_from_the_transport_handler_is_refused_at_once():
    holder = {}

    def handler(request):
        return holder["rig"].get()

    rig = Rig(handler)
    holder["rig"] = rig
    with pytest.raises(SessionBusy):
        rig.get()
    assert not rig.state.busy and rig.state.phase is not SessionPhase.BROKEN


# ---------- close races ----------

def test_a_request_after_close_is_refused_and_asks_nothing():
    rig = Rig()
    rig.session.close()
    with pytest.raises(SessionClosed) as caught:
        rig.get()
    assert str(caught.value) == "the session is closed or broken" and caught.value.proven_unsent
    assert "check" not in rig.log and "send" not in rig.log


def test_close_during_a_request_defers_everything_withholds_the_result_and_the_request_thread_cleans_up():
    hold = Hold()
    rig = Rig(hold)
    call = Call(rig.get)
    call.start()
    assert hold.entered.wait(10)
    rig.session.close()  # returns at once
    assert rig.session.terminated and not rig.session.cleanup_complete
    assert rig.closes == [] and rig.finishes == []  # neither the client close nor the finish while work is active
    with pytest.raises(SessionClosed):
        rig.get()
    hold.release.set()
    error = call.finish().error
    assert isinstance(error, SessionEndedDuringRequest) and error.request_sent is True and not error.proven_unsent
    assert str(error) == "the session ended while the request was running: the result was withheld"
    assert rig.log == ["check", "send", "client-close", "finish"] and rig.closes == [call.tid]
    assert rig.finishes == [(U, call.tid)] and rig.session.cleanup_complete
    rig.session.close()
    assert len(rig.finishes) == 1  # a second close claims nothing


def test_a_request_that_completes_before_close_delivers_and_a_later_close_claims_the_cleanup():
    rig = Rig()
    assert rig.get().status == 200
    rig.session.close()
    assert rig.finishes == [(U, threading.get_ident())] and rig.session.cleanup_complete


@pytest.mark.parametrize("status, kind, error", [(429, "RATE_LIMIT", RateLimited), (418, "BAN", ProviderBanned),
                                                 (451, "GEO", GeoRestricted)])
def test_a_restriction_is_recorded_before_the_error_and_before_any_finish_even_when_close_arrives_first(
        status, kind, error):
    hold = Hold(lambda r: httpx.Response(status, headers={"Retry-After": "3600"}))
    rig = Rig(hold)
    call = Call(rig.get)
    call.start()
    assert hold.entered.wait(10)
    rig.session.close()  # close wins the ordering, but the running request must still record what it saw
    hold.release.set()
    original = call.finish().error
    assert isinstance(original, error) and original.request_sent is True  # the original error, not the withheld one
    assert rig.records == [(kind, status)]
    assert rig.log == ["check", "send", "record", "client-close", "finish"]
    assert rig.finishes == [(F, call.tid)] and rig.session.cleanup_complete


def test_a_restriction_without_a_close_is_recorded_and_leaves_the_session_open():
    rig = Rig(lambda r: httpx.Response(429, headers={"Retry-After": "3600"}))
    with pytest.raises(RateLimited):
        rig.get()
    assert rig.records == [("RATE_LIMIT", 429)] and rig.finishes == []
    assert rig.state.phase is SessionPhase.ACTIVE and rig.state.aggregate is F


# ---------- failures of the request itself ----------

def test_a_malformed_body_and_an_oversized_body_fail_the_request_but_not_the_session():
    for body in (b"not json", b"[" + b"1," * 4000 + b"1]"):
        rig = Rig(lambda r, b=body: httpx.Response(200, content=b))
        with pytest.raises(MalformedResponse) as caught:
            rig.get()
        assert caught.value.request_sent is True and rig.state.phase is SessionPhase.ACTIVE
        assert rig.state.aggregate is F and rig.get is not None


def test_retry_exhaustion_after_answers_is_a_failure_and_after_a_timeout_is_unknown():
    rig = Rig(lambda r: httpx.Response(503))
    with pytest.raises(ProviderUnavailable) as caught:
        rig.get()
    assert caught.value.request_sent is True and rig.state.aggregate is F and rig.state.phase is SessionPhase.ACTIVE
    replies = iter([httpx.Response(503), httpx.ReadTimeout("t")])

    def mixed(request):
        item = next(replies)
        if isinstance(item, Exception):
            raise item
        return item
    rig = Rig(mixed)
    with pytest.raises(ProviderUnavailable) as caught:
        rig.get()
    assert caught.value.request_sent is None  # cumulative: the timeout may hide a delivered request
    assert rig.state.aggregate is U and rig.state.phase is SessionPhase.ACTIVE


def test_a_timeout_is_unknown_and_the_session_stays_usable():
    def slow(request):
        raise httpx.ReadTimeout("t")
    rig = Rig(slow)
    with pytest.raises(ProviderUnavailable) as caught:
        rig.get()
    assert caught.value.request_sent is None and rig.state.aggregate is U and not rig.session.terminated


def test_a_revocation_on_a_retry_keeps_the_cumulative_send_state_and_does_not_break_the_session():
    rig = Rig(lambda r: httpx.Response(503), checks=[None, CapabilityGateRefused(Code.REVOKED, endpoint=PATH)])
    with pytest.raises(CapabilityGateRefused) as caught:
        rig.get()
    assert caught.value.request_sent is True  # the first attempt WAS answered, whatever the last refusal says
    assert rig.state.phase is SessionPhase.ACTIVE and rig.gate.ended is False and rig.log.count("send") == 1


def test_a_temporary_gate_refusal_is_recoverable():
    rig = Rig(checks=[CapabilityGateRefused(Code.ACTIVE_RESTRICTION, endpoint=PATH)])
    with pytest.raises(CapabilityGateRefused) as caught:
        rig.get()
    assert caught.value.proven_unsent and "send" not in rig.log and rig.state.phase is SessionPhase.ACTIVE
    assert rig.get().status == 200 and rig.state.aggregate is U  # the call recovers: FAILED then UNKNOWN is UNKNOWN


# ---------- terminal gate failures ----------

@pytest.mark.parametrize("script, gate_broken, status", [
    (Ends(SessionLost("this gate session has ended", request_sent=False), broken=False), False,
     GateFinishStatus.NOT_HELD),
    (Ends(ProviderGateUnavailable("the marker could not be confirmed saved", request_sent=False)), True,
     GateFinishStatus.SKIPPED_BROKEN),
    (Ends(RuntimeError("unexpected"), broken=True), True, GateFinishStatus.SKIPPED_BROKEN),
], ids=["session-lost", "unknown-commit", "unexpected-gate-error"])
def test_a_gate_that_has_ended_breaks_the_session_and_cleanup_never_releases(script, gate_broken, status):
    rig = Rig(checks=[script])
    with pytest.raises(ProviderGateUnavailable) as caught:
        rig.get()
    assert caught.value.request_sent is False and "send" not in rig.log  # the original error, nothing was sent
    broken_with(rig, BreakReason.GATE_ENDED)
    assert rig.gate._broken is gate_broken and rig.session.finish_status is status


def test_a_failed_restriction_save_breaks_the_session_and_forbids_release():
    rig = Rig(lambda r: httpx.Response(429, headers={"Retry-After": "3600"}))
    rig.record_raises = RuntimeError("save failed")
    with pytest.raises(ProviderGateUnavailable) as caught:
        rig.get()
    assert caught.value.request_sent is True  # the reply WAS read
    broken_with(rig, BreakReason.GATE_ENDED)
    assert rig.session.finish_status is GateFinishStatus.SKIPPED_BROKEN


def test_a_response_is_withheld_when_the_gate_ended_during_the_request():
    holder = {}

    def handler(request):
        holder["rig"].gate._ended = True  # the gate lost its marker while the request was on the wire
        return ok(request)
    rig = Rig(handler)
    holder["rig"] = rig
    with pytest.raises(SessionEndedDuringRequest) as caught:
        rig.get()
    assert caught.value.request_sent is True
    broken_with(rig, BreakReason.GATE_ENDED)


# ---------- unexpected exceptions and cancellation ----------

def test_an_unexpected_exception_propagates_as_the_same_object_and_breaks_the_session():
    cause = ValueError("inner")
    boom = RuntimeError("boom")
    boom.__cause__ = cause

    def handler(request):
        raise boom
    rig = Rig(handler)
    with pytest.raises(RuntimeError) as caught:
        rig.get()
    assert caught.value is boom and caught.value.__cause__ is cause and caught.traceback  # same object, same chain
    assert any("handler" in str(entry.frame.code.name) for entry in caught.traceback)
    broken_with(rig, BreakReason.INTERNAL_ERROR)


@pytest.mark.parametrize("exc", [KeyboardInterrupt(), SystemExit(3), GeneratorExit()])
def test_cancellation_propagates_unchanged_breaks_the_session_and_proposes_unknown(exc):
    def handler(request):
        raise exc
    rig = Rig(handler)
    with pytest.raises(type(exc)) as caught:
        rig.get()
    assert caught.value is exc
    broken_with(rig, BreakReason.CANCELLED)


def test_a_bad_path_is_a_plain_value_error_that_breaks_the_session_and_asks_nothing():
    rig = Rig()
    with pytest.raises(ValueError, match="not an allowed public endpoint"):
        rig.get("/v1/other")
    assert rig.log == ["client-close", "finish"]  # the client raised before the gate was asked or anything was sent
    broken_with(rig, BreakReason.INTERNAL_ERROR)


# ---------- cleanup failures never replace the request outcome ----------

def test_a_cleanup_exception_does_not_replace_the_original_request_exception():
    hold = Hold(lambda r: (_ for _ in ()).throw(RuntimeError("request failure")))
    rig = Rig(hold)
    rig.finish_raises = RuntimeError("SECRET cleanup failure")
    call = Call(rig.get)
    call.start()
    assert hold.entered.wait(10)
    rig.session.close()
    hold.release.set()
    error = call.finish().error
    assert isinstance(error, RuntimeError) and str(error) == "request failure"  # the request's own error wins
    assert rig.session.cleanup_complete and len(rig.finishes) == 1


def test_a_cleanup_exception_does_not_replace_a_withheld_result_error():
    hold = Hold()
    rig = Rig(hold)
    rig.finish_raises = RuntimeError("cleanup failure")
    call = Call(rig.get)
    call.start()
    assert hold.entered.wait(10)
    rig.session.close()
    hold.release.set()
    assert isinstance(call.finish().error, SessionEndedDuringRequest) and rig.session.cleanup_complete


def test_a_base_exception_from_the_request_path_cleanup_is_not_swallowed_and_chains_the_request_error():
    hold = Hold(lambda r: (_ for _ in ()).throw(RuntimeError("request failure")))
    rig = Rig(hold)
    rig.finish_raises = KeyboardInterrupt()
    call = Call(rig.get)
    call.start()
    assert hold.entered.wait(10)
    rig.session.close()
    hold.release.set()
    error = call.finish().error
    assert isinstance(error, KeyboardInterrupt) and isinstance(error.__context__, RuntimeError)
    assert rig.session.cleanup_complete and rig.session.terminated


def test_a_cleanup_failure_on_the_request_path_completes_the_state_once_and_a_later_close_claims_nothing(monkeypatch):
    from tradeplat.market_data import network_session as ses
    completions = []
    real = ses.complete_request

    def counting(*a, **k):
        completions.append(1)
        return real(*a, **k)
    monkeypatch.setattr(ses, "complete_request", counting)
    hold = Hold()
    rig = Rig(hold)
    rig.finish_raises = RuntimeError("cleanup failure")
    call = Call(rig.get)
    call.start()
    assert hold.entered.wait(10)
    rig.session.close()  # sees cleanup_complete False and must not clean up itself
    assert not rig.session.cleanup_complete and rig.finishes == []
    hold.release.set()
    assert isinstance(call.finish().error, SessionEndedDuringRequest)
    assert completions == [1] and rig.session.cleanup_complete and rig.state.phase is SessionPhase.CLOSED
    rig.session.close()
    with pytest.raises(SessionClosed):
        rig.get()
    assert completions == [1] and len(rig.finishes) == 1 and rig.closes == [call.tid]


def test_a_cleanup_failure_after_a_broken_request_never_reopens_the_session():
    rig = Rig(checks=[Ends(RuntimeError("unexpected"))])
    rig.finish_raises = RuntimeError("cleanup failure")
    with pytest.raises(ProviderGateUnavailable):
        rig.get()
    assert rig.session.cleanup_complete and rig.state.phase is SessionPhase.BROKEN
    with pytest.raises(SessionClosed):
        rig.get()
    rig.session.close()
    assert len(rig.finishes) == 1


# ---------- boundaries ----------

def test_a_request_cannot_reach_a_real_network_or_the_factory():
    from tradeplat.market_data.network_factory import RealNetworkRefused, open_real_session
    rig = Rig()
    assert rig.transport._client._transport.__class__ is httpx.MockTransport  # the only transport that can exist
    with pytest.raises(RealNetworkRefused):
        open_real_session()


def test_this_file_does_not_sleep_or_open_a_real_connection():
    from pathlib import Path
    source = Path(__file__).read_text(encoding="utf-8")
    for needle in ("time." + "sleep", "soc" + "ket.create_connection", "req" + "uests.", "HTTP" + "Transport("):
        assert needle not in source, needle
