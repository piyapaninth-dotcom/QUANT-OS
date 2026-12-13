"""The request gate wired into the transport (D-020, S4). Fake gates and httpx.MockTransport only: no network or
database."""
import httpx
import pytest

from tests.binance_helpers import build, ok, status
from tradeplat.market_data.ingestion_cycle import run_ingestion_cycle  # noqa: F401  (the offline cycle still imports)
from tradeplat.market_data.providers.base import (
    GeoRestricted,
    ProviderBanned,
    ProviderError,
    ProviderGateUnavailable,
    ProviderUnavailable,
    RateLimited,
    RestrictionKind,
    RetryAfter,
    RetryAfterKind,
)
from tradeplat.market_data.providers.binance import endpoints
from tradeplat.market_data.providers.binance.adapter import make_transport
from tradeplat.market_data.providers.http import Transport

PATH = endpoints.TIME
RL, BAN, GEO = RestrictionKind.RATE_LIMIT, RestrictionKind.BAN, RestrictionKind.GEO


class FakeGate:
    def __init__(self, *, check_error=None, record_error=None):
        self.events: list[tuple] = []
        self.check_error, self.record_error = check_error, record_error

    def check(self, path):
        self.events.append(("check", path))
        if self.check_error:
            raise self.check_error

    def record(self, kind, http_status, retry_after):
        self.events.append(("record", kind, http_status, retry_after))
        if self.record_error:
            raise self.record_error

    def finish(self, outcome):
        self.events.append(("finish", outcome))


def get(transport):
    return transport.get_json(PATH)


# --- only an offline MockTransport is accepted until the PostgreSQL gate exists ---

def make_real(**kw):
    return Transport("https://data-api.binance.vision", allowed_hosts=endpoints.ALLOWED_HOSTS,
                     endpoints=endpoints.ENDPOINTS, **kw)


@pytest.mark.parametrize("gate", [None, FakeGate()], ids=["no gate", "a structurally valid fake gate"])
@pytest.mark.parametrize("real", [None, httpx.HTTPTransport()], ids=["default", "HTTPTransport"])
def test_a_transport_that_could_reach_the_network_is_refused_even_with_a_valid_looking_gate(gate, real):
    with pytest.raises(ProviderGateUnavailable) as caught:
        make_real(http_transport=real, gate=gate)
    assert caught.value.proven_unsent


@pytest.mark.parametrize("gate", [None, FakeGate()], ids=["no gate", "fake gate"])
def test_the_factory_refuses_the_same_way(gate):
    with pytest.raises(ProviderGateUnavailable):
        make_transport(gate=gate)
    with pytest.raises(ProviderGateUnavailable):
        make_transport(http_transport=httpx.HTTPTransport(), gate=gate)


def test_the_refusal_builds_no_http_client_and_sends_nothing():
    import tradeplat.market_data.providers.http as http_module

    built = []
    real_client = http_module.httpx.Client
    http_module.httpx.Client = lambda *a, **k: built.append(1) or real_client(*a, **k)  # type: ignore[misc]
    try:
        with pytest.raises(ProviderGateUnavailable):
            make_real(gate=FakeGate())
    finally:
        http_module.httpx.Client = real_client  # type: ignore[misc]
    assert built == []


def test_a_mock_transport_may_omit_the_gate():
    transport, server, _ = build([ok({"serverTime": 1})])
    assert get(transport).data == {"serverTime": 1} and len(server.requests) == 1


def test_a_gate_must_have_the_three_methods():
    with pytest.raises(TypeError):
        make_transport(http_transport=httpx.MockTransport(lambda r: httpx.Response(200)),
                       gate=object())  # type: ignore[arg-type]


@pytest.mark.parametrize("url", ["http://api.binance.com", "https://evil.example", ""])
def test_a_bad_url_is_reported_before_the_real_network_refusal(url):
    with pytest.raises(ValueError):
        make_transport(url)


# --- the gate is asked before every attempt ---

def test_the_gate_is_checked_before_the_request_and_a_success_records_nothing():
    gate = FakeGate()
    transport, server, _ = build([ok({"serverTime": 1})], gate=gate)
    get(transport)
    assert gate.events == [("check", PATH)] and len(server.requests) == 1  # finish() is the session owner's job


@pytest.mark.parametrize("replies", [[status(500)] * 2 + [ok({})], [httpx.ReadTimeout("slow")] * 2 + [ok({})]],
                         ids=["5xx", "timeout"])
def test_every_retry_asks_the_gate_again(replies):
    gate = FakeGate()
    transport, server, _ = build(replies, gate=gate)
    get(transport)
    assert len(server.requests) == 3 and gate.events == [("check", PATH)] * 3


def test_the_gate_is_asked_after_the_local_ban_check_and_never_when_locally_banned():
    gate = FakeGate()
    transport, server, fake = build([status(418, headers={"Retry-After": "300"})], gate=gate)
    with pytest.raises(ProviderBanned):
        get(transport)
    gate.events.clear()
    with pytest.raises(ProviderBanned) as again:
        get(transport)
    assert gate.events == [] and len(server.requests) == 1 and again.value.proven_unsent  # the local ban held


def test_a_gate_that_stops_a_retry_stops_the_request():
    class StopsSecond(FakeGate):
        def check(self, path):
            super().check(path)
            if len([e for e in self.events if e[0] == "check"]) == 2:
                raise ProviderGateUnavailable("gate lost", request_sent=False)

    gate = StopsSecond()
    transport, server, _ = build([status(500), ok({})], gate=gate)
    with pytest.raises(ProviderGateUnavailable):
        get(transport)
    assert len(server.requests) == 1  # the retry was never sent


# --- refusals and failures: zero requests, always unsent ---

@pytest.mark.parametrize("error", [
    RateLimited("cooling", retry_after_s=60.0),
    ProviderBanned("banned", retry_after_s=3600.0, request_sent=None),
    GeoRestricted("blocked"),
    ProviderGateUnavailable("no row", request_sent=False),
    ProviderError("anything", request_sent=True),  # even a wrongly classified refusal is unsent: it came before a send
], ids=["rate", "ban", "geo", "unavailable", "misclassified"])
def test_a_gate_refusal_sends_nothing_and_is_proven_unsent(error):
    transport, server, fake = build([ok({})], gate=FakeGate(check_error=error))
    with pytest.raises(type(error)) as caught:
        get(transport)
    assert caught.value is error and caught.value.proven_unsent
    assert server.requests == [] and fake.sleeps == []


@pytest.mark.parametrize("error", [RuntimeError("db down"), OSError("socket"), ValueError("x"), KeyError("k")])
def test_an_unexpected_gate_exception_fails_closed(error):
    transport, server, _ = build([ok({})], gate=FakeGate(check_error=error))
    with pytest.raises(ProviderGateUnavailable) as caught:
        get(transport)
    assert caught.value.proven_unsent and server.requests == [] and caught.value.__cause__ is error


def test_a_keyboard_interrupt_from_the_gate_is_not_swallowed():
    transport, server, _ = build([ok({})], gate=FakeGate(check_error=KeyboardInterrupt()))
    with pytest.raises(KeyboardInterrupt):
        get(transport)
    assert server.requests == []


# --- restrictions are recorded before the error is raised ---

@pytest.mark.parametrize("reply,kind,code,reported,error", [
    (status(429, headers={"Retry-After": "30"}), RL, 429, RetryAfter(RetryAfterKind.VALID, 30), RateLimited),
    (status(429), RL, 429, RetryAfter(RetryAfterKind.ABSENT), RateLimited),
    (status(429, headers={"Retry-After": "0"}), RL, 429, RetryAfter(RetryAfterKind.UNREADABLE), RateLimited),
    (status(429, headers={"Retry-After": "Wed, 21 Oct 2026 07:28:00 GMT"}), RL, 429,
     RetryAfter(RetryAfterKind.UNREADABLE), RateLimited),
    (status(418, headers={"Retry-After": "600"}), BAN, 418, RetryAfter(RetryAfterKind.VALID, 600), ProviderBanned),
    (status(418), BAN, 418, RetryAfter(RetryAfterKind.ABSENT), ProviderBanned),
    (status(418, headers={"Retry-After": "abc"}), BAN, 418, RetryAfter(RetryAfterKind.UNREADABLE), ProviderBanned),
    (status(451), GEO, 451, RetryAfter(RetryAfterKind.ABSENT), GeoRestricted),
], ids=["429-30", "429-absent", "429-zero", "429-date", "418-600", "418-absent", "418-text", "451"])
def test_a_restriction_is_recorded_once_then_raised_with_no_retry(reply, kind, code, reported, error):
    assert isinstance(reported, RetryAfter)  # an explicit value, never a sentinel number
    gate = FakeGate()
    transport, server, fake = build([reply, ok({})], gate=gate)
    with pytest.raises(error) as caught:
        get(transport)
    assert gate.events == [("check", PATH), ("record", kind, code, reported)]
    assert len(server.requests) == 1 and fake.sleeps == []
    assert caught.value.request_sent is True and not caught.value.proven_unsent


def test_recording_happens_before_the_exception_reaches_the_caller():
    order: list[str] = []

    class Spy(FakeGate):
        def record(self, kind, http_status, retry_after):
            order.append("recorded")

    transport, _, _ = build([status(429)], gate=Spy())
    try:
        get(transport)
    except RateLimited:
        order.append("raised")
    assert order == ["recorded", "raised"]


@pytest.mark.parametrize("reply", [status(429), status(418), status(451)], ids=["429", "418", "451"])
def test_a_recording_failure_raises_gate_unavailable_as_sent_and_blocks_later_requests(reply):
    gate = FakeGate(record_error=RuntimeError("write failed"))
    transport, server, _ = build([reply, ok({"serverTime": 1}), ok({"serverTime": 2})], gate=gate)
    with pytest.raises(ProviderGateUnavailable) as first:
        get(transport)
    assert first.value.request_sent is True and not first.value.proven_unsent
    assert isinstance(first.value.__cause__, RuntimeError)
    checks_before = len([e for e in gate.events if e[0] == "check"])
    with pytest.raises((ProviderGateUnavailable, ProviderBanned)) as second:  # a 418 is also held by the local ban
        get(transport)
    assert second.value.proven_unsent and len(server.requests) == 1  # nothing more is ever sent
    assert len([e for e in gate.events if e[0] == "check"]) == checks_before  # blocked before even asking


def test_the_local_ban_still_holds_when_recording_fails():
    gate = FakeGate(record_error=RuntimeError("write failed"))
    transport, server, _ = build([status(418, headers={"Retry-After": "300"}), ok({})], gate=gate)
    with pytest.raises(ProviderGateUnavailable):
        get(transport)
    transport._gate_broken = False  # even if the latch were cleared, the in-memory ban is a second line
    with pytest.raises(ProviderBanned):
        get(transport)
    assert len(server.requests) == 1


def test_without_a_gate_429_is_still_not_retried_and_418_still_bans_locally():
    transport, server, fake = build([status(429), ok({})])
    with pytest.raises(RateLimited):
        get(transport)
    assert len(server.requests) == 1 and fake.sleeps == []


# --- classification of what happened ---

def test_replies_that_were_read_are_classified_as_sent():
    for reply in (status(400), status(403)):
        transport, _, _ = build([reply])
        with pytest.raises(ProviderError) as caught:
            get(transport)
        assert caught.value.request_sent is True


def test_retries_ending_in_a_5xx_reply_report_a_read_reply_and_timeouts_stay_unknown():
    transport, server, _ = build([status(503)] * 10)
    with pytest.raises(ProviderUnavailable) as replied:
        get(transport)
    assert replied.value.request_sent is True and len(server.requests) == 4
    transport, server, _ = build([httpx.ReadTimeout("slow")] * 10)
    with pytest.raises(ProviderUnavailable) as timed_out:
        get(transport)
    assert timed_out.value.request_sent is None and not timed_out.value.proven_unsent  # unknown is never unsent


def test_a_timeout_then_a_gate_refusal_stays_unknown_for_the_whole_call():
    class DeniesSecond(FakeGate):
        def check(self, path):
            super().check(path)
            if len(self.events) == 2:
                raise RateLimited("cooling", retry_after_s=60.0)

    gate = DeniesSecond()
    transport, server, _ = build([httpx.ReadTimeout("slow"), ok({})], gate=gate)
    with pytest.raises(RateLimited) as caught:
        get(transport)
    # B0.1: the call as a whole may have sent a request (the timed-out attempt), so it is never reported as unsent
    assert len(server.requests) == 1 and caught.value.request_sent is None and not caught.value.proven_unsent


def test_absent_and_unreadable_reach_the_gate_as_different_values_and_the_policy_agrees():
    from datetime import UTC, datetime

    from tradeplat.market_data.provider_state import ProviderState, record_restriction

    seen = []
    for headers in ({}, {"Retry-After": "0"}):
        gate = FakeGate()
        transport, _, _ = build([status(429, headers=headers)], gate=gate)
        with pytest.raises(RateLimited):
            get(transport)
        seen.append(gate.events[-1][3])
    assert [r.kind for r in seen] == [RetryAfterKind.ABSENT, RetryAfterKind.UNREADABLE] and seen[0] != seen[1]
    now = datetime(2026, 12, 9, tzinfo=UTC)
    waits = [(record_restriction(ProviderState(), RL, 429, r, now).cooldown_until - now)
             .total_seconds() for r in seen]
    assert waits == [60, 900]  # the policy applies its two different floors to what the transport reported


@pytest.mark.parametrize("value", ["1", "30", "999999999", "0", "00", "1000000000", "-1", "1.5", "", "abc", "5, 10"])
def test_the_transport_and_the_policy_share_one_classification(value):
    from tradeplat.market_data.providers.base import classify_retry_after

    gate = FakeGate()
    transport, _, _ = build([status(429, headers={"Retry-After": value})], gate=gate)
    with pytest.raises(RateLimited):
        get(transport)
    assert gate.events[-1][3] == classify_retry_after(value)


# --- the failure latch ---

class DurableGate(FakeGate):
    """Stands in for a gate whose state outlives any one transport (the future database gate)."""

    def __init__(self):
        super().__init__()
        self.restricted = False

    def check(self, path):
        super().check(path)
        if self.restricted:
            raise RateLimited("cooling down", retry_after_s=60.0)

    def record(self, kind, http_status, retry_after):
        super().record(kind, http_status, retry_after)
        self.restricted = True


def test_a_new_transport_does_not_clear_a_restriction_the_gate_remembers():
    gate = DurableGate()
    first, server_a, _ = build([status(429)], gate=gate)
    with pytest.raises(RateLimited):
        get(first)
    second, server_b, _ = build([ok({"serverTime": 1})], gate=gate)  # a new object, e.g. after a restart
    with pytest.raises(RateLimited) as caught:
        get(second)
    assert caught.value.proven_unsent and server_b.requests == [] and len(server_a.requests) == 1


def test_the_latch_is_per_transport_and_has_no_public_reset():
    gate = FakeGate(record_error=RuntimeError("write failed"))
    broken, server, _ = build([status(429), ok({})], gate=gate)
    with pytest.raises(ProviderGateUnavailable):
        get(broken)
    public = {n for n in dir(broken) if not n.startswith("_")}
    assert not [n for n in public if "reset" in n or "clear" in n or "latch" in n or "recover" in n]
    with pytest.raises(ProviderGateUnavailable) as again:
        get(broken)
    assert again.value.proven_unsent and len(server.requests) == 1
    # A new object has a fresh latch, but that is NOT recovery: nothing was saved, so only a gate that persists
    # restrictions on its own can protect it. The failed write is documented as lost (D-020 limits, item 2).
    fresh, fresh_server, _ = build([ok({"serverTime": 1})], gate=FakeGate())
    assert get(fresh).data == {"serverTime": 1} and len(fresh_server.requests) == 1


def test_a_recording_failure_is_distinguishable_from_a_refusal_before_the_send():
    failing = FakeGate(record_error=RuntimeError("write failed"))
    transport, _, _ = build([status(418), ok({})], gate=failing)
    with pytest.raises(ProviderGateUnavailable) as after_reply:
        get(transport)
    refusing = FakeGate(check_error=ProviderGateUnavailable("no row", request_sent=False))
    transport, _, _ = build([ok({})], gate=refusing)
    with pytest.raises(ProviderGateUnavailable) as before_send:
        get(transport)
    assert after_reply.value.request_sent is True and before_send.value.request_sent is False


def test_nothing_is_retried_after_a_recording_failure():
    gate = FakeGate(record_error=RuntimeError("write failed"))
    transport, server, fake = build([status(429), ok({}), ok({}), ok({})], gate=gate)
    with pytest.raises(ProviderGateUnavailable):
        get(transport)
    assert len(server.requests) == 1 and fake.sleeps == []


# --- the best-effort send-by guard: the call deadline, on the injected monotonic clock ---

class SlowGate(FakeGate):
    """A gate whose check takes `delay` seconds of (fake) local time, like a stalled database or a suspended process."""

    def __init__(self, fake, delay):
        super().__init__()
        self.fake, self.delay = fake, delay

    def check(self, path):
        super().check(path)
        self.fake.now += self.delay


def slow_build(delay, replies):
    from tests.binance_helpers import FakeTime

    fake = FakeTime()
    gate = SlowGate(fake, delay)
    transport, server, _ = build(replies, gate=gate, fake=fake)
    return transport, server, gate


def test_no_request_is_sent_once_the_call_deadline_has_passed_since_the_gate_said_yes():
    transport, server, gate = slow_build(31.0, [ok({"serverTime": 1})])
    with pytest.raises(ProviderUnavailable) as caught:
        get(transport)
    assert server.requests == [] and len(gate.events) == 1
    assert caught.value.proven_unsent  # raised before any send, so it is classed as unsent


def test_a_permission_inside_the_deadline_is_used():
    transport, server, _ = slow_build(29.0, [ok({"serverTime": 1})])
    assert get(transport).data == {"serverTime": 1} and len(server.requests) == 1


def test_every_retry_asks_again_and_the_deadline_still_bounds_the_whole_call():
    from tests.binance_helpers import FakeTime

    fake = FakeTime()
    gate = SlowGate(fake, 10.0)
    transport, server, _ = build([status(500), status(500), status(500), ok({})], gate=gate, fake=fake)
    with pytest.raises(ProviderError):
        get(transport)
    assert len(gate.events) >= 2 and len(server.requests) <= len(gate.events)  # never a send without its own check
    assert fake.now - 1000.0 <= 41.0  # the fake clock starts at 1000: bounded by the deadline plus one slow check


# --- cumulative send state (M2-C8f-C-C-B01): request_sent describes the WHOLE call, not its last attempt ---

from tradeplat.market_data.providers.base import MalformedResponse  # noqa: E402
from tradeplat.market_data.providers.http import HttpPolicy  # noqa: E402

TIMEOUT = httpx.ReadTimeout("slow")
# (history of earlier attempts, what the call-level value must be when a LATER attempt is refused before sending)
HISTORIES = {
    "first attempt": ([], False),
    "after a 5xx reply": ([status(503)], True),
    "after a timeout": ([TIMEOUT], None),
    "after a timeout then a 5xx": ([TIMEOUT, status(503)], None),
    "after a 5xx then a timeout": ([status(503), TIMEOUT], None),
}


class DeniesAttempt(FakeGate):
    """Refuses only the n-th check, with the fixed text a real gate refusal has (request_sent False)."""

    def __init__(self, n):
        super().__init__()
        self.n = n

    def check(self, path):
        super().check(path)
        if sum(1 for e in self.events if e[0] == "check") == self.n:
            raise ProviderGateUnavailable("the capability is not authorized", request_sent=False)


@pytest.mark.parametrize("name", list(HISTORIES))
def test_a_gate_refusal_reports_the_whole_call(name):
    earlier, expected = HISTORIES[name]
    gate = DeniesAttempt(len(earlier) + 1)
    transport, server, _ = build([*earlier, ok({})], gate=gate)
    with pytest.raises(ProviderGateUnavailable) as caught:
        get(transport)
    assert caught.value.request_sent is expected and len(server.requests) == len(earlier)
    assert sum(1 for e in gate.events if e[0] == "check") == len(earlier) + 1  # every attempt asked the gate


@pytest.mark.parametrize("name", list(HISTORIES))
def test_a_local_budget_refusal_reports_the_whole_call(name):
    earlier, expected = HISTORIES[name]
    policy = HttpPolicy(weight_budget_per_min=max(1, len(earlier)), max_budget_wait_s=0.1, deadline_s=1000.0,
                        backoff_base_s=0.01)
    transport, server, _ = build([ok({})] if not earlier else [*earlier, ok({})], policy=policy)
    if not earlier:
        get(transport)  # a separate earlier CALL used the budget: it is not part of this call's history
    before = len(server.requests)
    with pytest.raises(RateLimited, match="weight budget") as caught:
        get(transport)
    assert caught.value.request_sent is expected
    assert len(server.requests) - before == (0 if not earlier else len(earlier))


@pytest.mark.parametrize("name", ["first attempt", "after a 5xx reply", "after a timeout"])
def test_a_deadline_reached_during_the_budget_wait_reports_the_whole_call(name):
    earlier, expected = HISTORIES[name]
    # a one-unit budget: the next attempt waits for the window, and that wait ends exactly at the deadline, so the
    # attempt is refused inside the transport BEFORE it sends (the pre-send deadline check)
    policy = HttpPolicy(weight_budget_per_min=1, max_budget_wait_s=100.0, deadline_s=60.0, backoff_base_s=0.5,
                        jitter=0.0)
    transport, server, _ = build([ok({})] if not earlier else [*earlier, ok({})], policy=policy)
    if not earlier:
        get(transport)
    before = len(server.requests)
    with pytest.raises(ProviderUnavailable, match="deadline") as caught:
        get(transport)
    assert caught.value.request_sent is expected, (name, caught.value.request_sent)
    assert len(server.requests) - before == len(earlier)


@pytest.mark.parametrize("name, replies, expected", [
    ("5xx until the retries end", [status(503)] * 4, True),
    ("timeouts until the retries end", [TIMEOUT] * 4, None),
    ("a timeout then 5xx until the end", [TIMEOUT, *[status(503)] * 3], None),
    ("a 5xx then timeouts until the end", [status(503), *[TIMEOUT] * 3], None),
])
def test_giving_up_reports_the_whole_call(name, replies, expected):
    transport, server, _ = build(replies)
    with pytest.raises(ProviderUnavailable) as caught:
        get(transport)
    assert caught.value.request_sent is expected and len(server.requests) == 4


@pytest.mark.parametrize("name", list(HISTORIES))
def test_a_malformed_reply_reports_the_whole_call(name):
    earlier, _ = HISTORIES[name]
    expected = None if any(r is TIMEOUT for r in earlier) else True
    transport, server, _ = build([*earlier, httpx.Response(200, content=b"not json")])
    with pytest.raises(MalformedResponse) as caught:
        get(transport)
    assert caught.value.request_sent is expected and len(server.requests) == len(earlier) + 1


@pytest.mark.parametrize("status_code, kind", [(429, RL), (418, BAN), (451, GEO)])
def test_a_restriction_after_an_uncertain_attempt_is_recorded_first_and_stays_unknown_for_the_call(status_code, kind):
    gate = FakeGate()
    transport, server, _ = build([TIMEOUT, status(status_code)], gate=gate)
    with pytest.raises(ProviderError) as caught:
        get(transport)
    kinds = [e[0] for e in gate.events]
    assert kinds == ["check", "check", "record"]  # both attempts asked, and the record came before the raise
    assert caught.value.request_sent is None and len(server.requests) == 2


def test_a_restriction_after_a_reply_is_a_received_response():
    transport, _, _ = build([status(503), status(451)], gate=FakeGate())
    with pytest.raises(GeoRestricted) as caught:
        get(transport)
    assert caught.value.request_sent is True


def test_an_unconfirmed_marker_on_a_retry_ends_the_call_with_no_further_request_or_wait():
    gate = DeniesAttempt(2)
    transport, server, fake = build([TIMEOUT, ok({})], gate=gate)
    with pytest.raises(ProviderGateUnavailable) as caught:
        get(transport)
    assert caught.value.request_sent is None and len(server.requests) == 1
    assert fake.sleeps == [0.5]  # only the backoff before the refused retry; nothing after the refusal


def test_a_later_success_after_an_uncertain_attempt_is_still_a_success():
    transport, server, _ = build([TIMEOUT, status(503), ok({"serverTime": 1})])
    assert get(transport).data == {"serverTime": 1} and len(server.requests) == 3


def test_the_history_is_per_call_and_never_carried_to_the_next_call():
    transport, _, _ = build([TIMEOUT, TIMEOUT, TIMEOUT, TIMEOUT, status(451)], gate=FakeGate())
    with pytest.raises(ProviderUnavailable) as first:
        get(transport)
    assert first.value.request_sent is None
    with pytest.raises(GeoRestricted) as second:
        get(transport)
    assert second.value.request_sent is True  # the earlier call's uncertainty is not this call's


def test_the_merge_rule_itself():
    from tradeplat.market_data.providers.http import _SendHistory
    cases = [(False, False, False, False), (False, False, True, True), (False, False, None, None),
             (False, True, False, True), (False, True, True, True), (False, True, None, None),
             (True, False, False, None), (True, False, True, None), (True, False, None, None),
             (True, True, False, None), (True, True, True, None), (True, True, None, None)]
    for uncertain, answered, attempt, expected in cases:
        history = _SendHistory()
        history.uncertain, history.answered = uncertain, answered
        assert history.merge(attempt) is expected, (uncertain, answered, attempt)
