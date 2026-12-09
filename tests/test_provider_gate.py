"""The request-gate interface and the 'was a request sent?' classification (D-020, S2). Interface only: nothing here
touches a database or the network, and the transport does not use the gate yet."""
import httpx
import pytest

from tests.binance_helpers import build, ok, status
from tradeplat.market_data.providers import base
from tradeplat.market_data.providers.base import (
    GateOutcome,
    GeoRestricted,
    MalformedResponse,
    ProviderBanned,
    ProviderError,
    ProviderGateUnavailable,
    ProviderUnavailable,
    RateLimited,
    RequestGate,
    RestrictionKind,
    RetryAfter,
    RetryAfterKind,
    UnsupportedInterval,
    UnsupportedSymbol,
)
from tradeplat.market_data.providers.binance import endpoints

# --- the Protocol ---

class FakeGate:
    def __init__(self) -> None:
        self.calls: list[tuple] = []

    def check(self, path: str) -> None:
        self.calls.append(("check", path))

    def record(self, kind: RestrictionKind, http_status: int, retry_after: RetryAfter) -> None:
        self.calls.append(("record", kind, http_status, retry_after))

    def finish(self, outcome: GateOutcome) -> None:
        self.calls.append(("finish", outcome))


class MissingFinish:
    def check(self, path: str) -> None: ...

    def record(self, kind: RestrictionKind, http_status: int, retry_after: RetryAfter) -> None: ...


def test_a_class_with_the_three_methods_satisfies_the_protocol():
    gate: RequestGate = FakeGate()
    gate.check("/api/v3/time")
    gate.record(RestrictionKind.BAN, 418, RetryAfter(RetryAfterKind.ABSENT))
    gate.finish(GateOutcome.UNKNOWN)
    assert isinstance(gate, RequestGate)
    absent = RetryAfter(RetryAfterKind.ABSENT)
    assert gate.calls == [("check", "/api/v3/time"), ("record", RestrictionKind.BAN, 418, absent),
                          ("finish", GateOutcome.UNKNOWN)]


def test_a_class_missing_a_method_does_not_satisfy_the_protocol():
    assert not isinstance(MissingFinish(), RequestGate)
    assert not isinstance(object(), RequestGate)


def test_the_protocol_has_exactly_check_record_and_finish():
    public = {n for n in vars(RequestGate) if not n.startswith("_")}
    assert public == {"check", "record", "finish"}


# --- the enums ---

def test_restriction_kinds():
    assert {k.value for k in RestrictionKind} == {"RATE_LIMIT", "BAN", "GEO"}
    assert RestrictionKind("BAN") is RestrictionKind.BAN


def test_gate_outcomes_keep_unknown_separate_from_failed():
    assert {o.value for o in GateOutcome} == {"SUCCESS", "FAILED", "UNKNOWN"}
    assert GateOutcome.UNKNOWN is not GateOutcome.FAILED


# --- request_sent ---

ALL_OLD_STYLE = [
    lambda: ProviderError("x"),
    lambda: ProviderUnavailable("x", endpoint="/p"),
    lambda: RateLimited("x", retry_after_s=1.0),
    lambda: RateLimited("x", retry_after_s=1.0, endpoint="/p"),
    lambda: ProviderBanned("x", retry_after_s=2.0, endpoint="/p"),
    lambda: GeoRestricted("x"),
    lambda: UnsupportedSymbol("x"),
    lambda: UnsupportedInterval("x"),
    lambda: MalformedResponse("x", endpoint="/p"),
]


@pytest.mark.parametrize("make", ALL_OLD_STYLE, ids=range(len(ALL_OLD_STYLE)))
def test_every_existing_error_still_builds_the_old_way_and_is_unclassified(make):
    error = make()
    assert isinstance(error, ProviderError)
    assert error.request_sent is None  # not classified: read as "may have been sent"
    assert error.proven_unsent is False


def test_only_a_proven_unsent_error_reports_proven_unsent():
    assert ProviderError("x", request_sent=False).proven_unsent is True
    assert ProviderError("x", request_sent=True).proven_unsent is False
    assert ProviderError("x", request_sent=None).proven_unsent is False


def test_gate_refusals_can_be_marked_as_not_sent():
    refusals = [
        RateLimited("cooling down", retry_after_s=60.0, endpoint="/p", request_sent=False),
        ProviderBanned("banned", retry_after_s=3600.0, endpoint="/p", request_sent=False),
        GeoRestricted("blocked", endpoint="/p", request_sent=False),
    ]
    assert all(r.proven_unsent for r in refusals)
    assert refusals[0].retry_after_s == 60.0 and refusals[1].retry_after_s == 3600.0
    assert str(refusals[2]) == "/p: blocked"  # the message format is unchanged


def test_the_gate_unavailable_error_is_a_provider_error_and_must_say_whether_a_request_was_sent():
    assert issubclass(ProviderGateUnavailable, ProviderError)
    before_send = ProviderGateUnavailable("no row", request_sent=False, endpoint="/api/v3/time")
    after_reply = ProviderGateUnavailable("write failed", request_sent=True)
    assert before_send.proven_unsent is True and after_reply.proven_unsent is False
    assert str(before_send) == "/api/v3/time: no row"
    with pytest.raises(TypeError):
        ProviderGateUnavailable("no classification given")  # type: ignore[call-arg]


def test_a_gate_unavailable_error_is_not_one_of_the_restriction_errors():
    error = ProviderGateUnavailable("x", request_sent=False)
    assert not isinstance(error, (RateLimited, ProviderBanned, GeoRestricted, ProviderUnavailable))


# --- unknown outcomes are never reported as unsent (against the real transport, offline) ---

def test_a_timeout_after_a_send_is_not_proven_unsent():
    transport, server, _ = build([httpx.ReadTimeout("slow")] * 10)
    with pytest.raises(ProviderUnavailable) as caught:
        transport.get_json(endpoints.TIME)
    assert len(server.requests) == 4  # the request really went out, more than once
    assert caught.value.proven_unsent is False


@pytest.mark.parametrize("reply", [status(500), status(429), status(418), status(451), status(400)],
                         ids=["500", "429", "418", "451", "400"])
def test_errors_the_transport_raises_today_are_never_claimed_as_unsent(reply):
    transport, _, _ = build([reply] * 10)
    with pytest.raises(ProviderError) as caught:
        transport.get_json(endpoints.TIME)
    assert caught.value.proven_unsent is False  # the transport does not classify yet: unknown, not unsent


def test_a_successful_call_is_untouched_by_the_new_interface():
    transport, _, _ = build([ok({"serverTime": 1})])
    assert transport.get_json(endpoints.TIME).data == {"serverTime": 1}


def test_the_interface_names_are_exported_from_the_base_module():
    for name in ("RequestGate", "RestrictionKind", "GateOutcome", "ProviderGateUnavailable"):
        assert hasattr(base, name)
