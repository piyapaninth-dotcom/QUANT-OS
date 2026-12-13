# ruff: noqa: F811
"""The scoped session on a REAL PostgreSQL gate (M2-C8f-D-B). Test-only: tradeplat is unchanged.

Part 1 is offline (this file's own hygiene). Part 2 builds NetworkSession objects through _open_mock_session with a
real Engine, the real CapabilityRequestGate and an httpx.MockTransport. It uses the guarded disposable PostgreSQL
fixture, so it is skipped locally without TEST_POSTGRES_URL: a local run does NOT show it to pass. Nothing here
touches a network.

Interim accounting, stated once. Every returned response makes the session propose UNKNOWN at cleanup, because the
client cannot yet report earlier uncertain attempts on a success. So a CLEAN successful session keeps its marker until
it expires and does not reset strikes. The tests below pin that as an availability cost of the interim rule, NOT as an
observed uncertain send. A releasing cleanup is reached only through an ordinary HTTP error (a FAILED aggregate).
"""
import ast
import dataclasses
from contextlib import contextmanager
from pathlib import Path

import httpx
import pytest

from tests.test_network_authorization_concurrency import register
from tests.test_network_authorization_contract import D2, policy
from tests.test_network_authorization_repository import activate, ref, rev, revoke_pg, rotate, seed, sql
from tests.test_network_deployment_concurrency import wait_until
from tests.test_network_factory import HOST, PATHS, config
from tests.test_network_request_gate import (  # noqa: F401  (engine is a fixture)
    CAP,
    PATH,
    engine,
    marker,
    others,
    prepare,
    state,
)
from tests.test_network_request_gate_record import BAN, GEO, RATE, restriction
from tests.test_network_session import HTTP, one, spy
from tradeplat.market_data.network_capabilities import Capability, DeploymentIdentity
from tradeplat.market_data.network_factory import RealNetworkRefused, open_real_session
from tradeplat.market_data.network_permission_contract import PermissionRefusalCode as Code
from tradeplat.market_data.network_request_gate import CapabilityGateRefused, GateFinishStatus
from tradeplat.market_data.network_session import SessionClosed, _open_mock_session
from tradeplat.market_data.network_session_state import BreakReason, SessionPhase
from tradeplat.market_data.provider_state import SessionLost
from tradeplat.market_data.providers.base import (
    GeoRestricted,
    ProviderBanned,
    ProviderError,
    ProviderGateUnavailable,
    RateLimited,
)

S = GateFinishStatus
GECKO = Capability.COINGECKO_REST_METADATA
SPOT = "binance_spot"


# ======================= part 1: offline hygiene of this file =======================

def test_this_module_neither_sleeps_nor_names_a_real_host_or_a_real_transport():
    source = Path(__file__).read_text(encoding="utf-8")
    for needle in ("sle" + "ep(", "soc" + "ket", "req" + "uests", "url" + "lib", "HTTP" + "Transport(",
                   "binance" + ".com", "coin" + "gecko.com"):
        assert needle not in source, needle  # every wait is bounded and polled; every host is example.test


def test_every_marker_or_restriction_statement_of_this_module_names_its_provider_row():
    tree = ast.parse(Path(__file__).read_text(encoding="utf-8"))
    bare, seen = [], 0
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and getattr(node.func, "id", None) == "sql":
            text = "".join(c.value for a in node.args[:2] for c in ast.walk(a)
                           if isinstance(c, ast.Constant) and isinstance(c.value, str))
            if ("UPDATE provider" + "_state") in text or ("DELETE FROM provider" + "_state") in text:  # noqa: S608
                seen += 1
                if "WHERE provider" not in text:
                    bare.append(node.lineno)
    assert bare == [] and seen >= 1  # an unscoped write would also hit the other capabilities' rows


# ======================= part 2: real PostgreSQL (CI only) =======================

def ok(_request):
    return httpx.Response(200, json={"ok": "1"})


class Wire:
    """The mock server: counts every request that actually reached the wire."""

    def __init__(self, handler=ok):
        self.handler, self.calls = handler, []

    def __call__(self, request):
        self.calls.append(request.url.path)
        return self.handler(request)


@contextmanager
def opened(engine, handler=ok, cap=CAP, http=HTTP, **over):
    wire = Wire(handler)
    session = _open_mock_session(config(cap, **over), engine, http_policy=http, endpoints={p: one for p in PATHS},
                                 mock_transport=httpx.MockTransport(wire), code_hosts=(HOST,), code_endpoints=PATHS)
    try:
        yield session, wire
    finally:
        session.close()  # idempotent; whatever a test left open is ended before the fixture resets the rows


def get(session):
    return session.get_json(PATH)


def expire(engine, cap=CAP):
    """Make ONE capability's marker expire by the database clock. Test-only; never a shortened TTL."""
    names = {Capability.BINANCE_REST_PUBLIC: SPOT, GECKO: "coingecko_rest_metadata"}
    sql(engine, "UPDATE provider_state SET in_flight_until = clock_timestamp() - interval '1 second' "
                "WHERE provider = :n", n=names[cap])


def clear_cooldown(engine):
    sql(engine, "UPDATE provider_state SET cooldown_until = clock_timestamp() - interval '1 second' "
                "WHERE provider = 'binance_spot'")


def clean(error: BaseException) -> None:
    shown = (str(error) + repr(error)).lower()
    for needle in ("select", "insert", "update ", "provider_state", "postgresql", "psycopg", "password", "host=", "://",
                   "traceback", "detail"):
        assert needle not in shown, needle


def refused_with(code, engine, **over):
    with opened(engine, **over) as (session, wire):
        with pytest.raises(CapabilityGateRefused) as caught:
            get(session)
        assert caught.value.code is code and caught.value.request_sent is False and wire.calls == []
        assert marker(engine) == (None, 0, None)
        clean(caught.value)
        return session


# ---------- construction ----------

def test_pg_building_a_session_changes_nothing_and_sends_nothing_and_the_factory_stays_off(engine):
    prepare(engine)
    before_rows = others(engine)
    with opened(engine) as (session, wire):
        assert marker(engine) == (None, 0, None) and wire.calls == [] and others(engine) == before_rows
        assert session._state.phase is SessionPhase.NEW and session.finish_status is S.NOT_FINISHED
        assert session._gate.ended is False and not session.terminated
    with pytest.raises(RealNetworkRefused):
        open_real_session()


# ---------- marker lifecycle ----------

def test_pg_the_first_request_acquires_one_marker_and_writes_nothing_else(engine):
    prepare(engine)
    before_rows = others(engine)
    with opened(engine) as (session, wire):
        assert get(session).status == 200 and wire.calls == [PATH]
        holder, epoch, until = marker(engine)
        assert isinstance(holder, str) and len(holder) == 36 and epoch == 1
        (clock,) = sql(engine, "SELECT clock_timestamp()")[0]
        assert 0 < (until - clock).total_seconds() <= 61  # deadline 30 s plus the 30 s margin, by the database clock
        manual, ban, cooldown, strikes, *_ = state(engine)
        assert (manual, ban, cooldown, strikes) == (False, None, None, 0)
        assert others(engine) == before_rows  # another capability's row was never touched


def test_pg_a_second_request_renews_the_same_holder_and_epoch(engine):
    prepare(engine)
    with opened(engine) as (session, _wire):
        get(session)
        first = marker(engine)
        get(session)
        second = marker(engine)
        assert second[:2] == first[:2] and second[2] > first[2]
        assert sql(engine, "SELECT count(*) FROM provider_state WHERE in_flight_holder IS NOT NULL")[0][0] == 1


def test_pg_a_live_marker_blocks_a_second_session_and_that_session_stays_usable(engine):
    prepare(engine)
    with opened(engine) as (a, _wa), opened(engine) as (b, wb):
        get(a)
        held = marker(engine)
        with pytest.raises(ProviderGateUnavailable) as caught:
            get(b)
        assert not isinstance(caught.value, CapabilityGateRefused) and caught.value.request_sent is False
        assert wb.calls == [] and marker(engine) == held and b._gate.ended is False
        assert b._state.phase is SessionPhase.ACTIVE and not b.terminated
        clean(caught.value)
        b.close()  # it never held a marker: nothing to release, nothing to lose
        assert b.finish_status is S.NOT_HELD and marker(engine) == held


def test_pg_an_expired_marker_is_taken_over_with_a_higher_epoch_and_an_open_old_holder_is_lost(engine):
    prepare(engine)
    with opened(engine) as (a, _wa), opened(engine) as (b, _wb):
        get(a)
        old = marker(engine)
        expire(engine)
        assert get(b).status == 200
        new = marker(engine)
        assert new[1] == old[1] + 1 and new[0] != old[0]
        with pytest.raises(SessionLost):
            get(a)  # the displaced session never resumes
        assert a._state.phase is SessionPhase.BROKEN and a._state.broken_reason is BreakReason.GATE_ENDED
        assert a.cleanup_complete and a.finish_status is S.KEPT_UNKNOWN  # a broken session never releases
        assert marker(engine) == new  # and it can never clear the new holder's marker
        with pytest.raises(SessionClosed):
            get(a)
        assert marker(engine) == new


def test_pg_a_finished_session_keeps_its_marker_and_a_new_holder_waits_for_expiry(engine):
    prepare(engine)
    with opened(engine) as (a, _wa):
        get(a)
        a.close()
        held = marker(engine)
        with pytest.raises(SessionClosed):
            get(a)  # a finished session cannot issue another request, and the refusal writes nothing
        assert marker(engine) == held
    with opened(engine) as (b, wb):
        with pytest.raises(ProviderGateUnavailable) as caught:
            get(b)
        assert not isinstance(caught.value, CapabilityGateRefused) and wb.calls == []
        expire(engine)
        assert get(b).status == 200 and marker(engine)[1] == held[1] + 1


# ---------- authorization ----------

def test_pg_a_revocation_blocks_the_next_request_and_a_newer_activation_restores_it(engine):
    prepare(engine)
    with opened(engine) as (session, wire):
        get(session)
        held = marker(engine)
        revoke_pg(engine, rev())
        with pytest.raises(CapabilityGateRefused) as caught:
            get(session)
        assert caught.value.code is Code.REVOKED and caught.value.request_sent is False and len(wire.calls) == 1
        assert marker(engine) == held and session._state.phase is SessionPhase.ACTIVE  # not renewed, not cleared
        clean(caught.value)
        activate(engine, ref(epoch=2))
        assert get(session).status == 200 and len(wire.calls) == 2  # re-read under the row lock, no fallback


def test_pg_a_newer_epoch_is_used_by_an_open_session_without_falling_back(engine):
    prepare(engine)
    with opened(engine) as (session, wire):
        get(session)
        activate(engine, ref(epoch=2))
        assert get(session).status == 200 and len(wire.calls) == 2
        revoke_pg(engine, rev(epoch=2))
        with pytest.raises(CapabilityGateRefused) as caught:
            get(session)
        assert caught.value.code is Code.REVOKED and len(wire.calls) == 2  # epoch 1 does not come back


def test_pg_a_request_already_past_its_marker_cannot_be_recalled_but_the_next_one_is_refused(engine):
    prepare(engine)

    def revoking(request):
        revoke_pg(engine, rev())  # runs on the wire: a held row lock would make this time out
        return ok(request)

    with opened(engine, revoking) as (session, wire):
        assert get(session).status == 200 and len(wire.calls) == 1
        with pytest.raises(CapabilityGateRefused) as caught:
            get(session)
        assert caught.value.code is Code.REVOKED and len(wire.calls) == 1


def test_pg_a_deployment_rotation_refuses_the_stale_identity_and_a_new_identity_works_fresh(engine):
    prepare(engine)
    with opened(engine) as (session, wire):
        get(session)
        rotate(engine, D2)
        with pytest.raises(CapabilityGateRefused) as caught:
            get(session)
        assert caught.value.code is Code.WRONG_DEPLOYMENT and len(wire.calls) == 1
    activate(engine, ref(epoch=2, deployment_id=D2), expected=D2)
    with opened(engine, expected_deployment=DeploymentIdentity(D2)) as (fresh, wf):
        expire(engine)  # the first session kept its marker (interim rule); a new holder may take it once it expires
        assert get(fresh).status == 200 and wf.calls == [PATH]


def test_pg_the_wrong_expected_identity_is_refused_before_any_marker_or_request(engine):
    prepare(engine)
    refused_with(Code.WRONG_DEPLOYMENT, engine, expected_deployment=DeploymentIdentity(D2))


def test_pg_missing_authorization_is_refused_before_any_marker_or_request(engine):
    seed(engine)
    refused_with(Code.MISSING_AUTHORIZATION, engine)


def test_pg_a_different_compiled_policy_is_a_mismatch(engine):
    prepare(engine)
    http = dataclasses.replace(HTTP, weight_budget_per_min=11)
    refused_with(Code.POLICY_MISMATCH, engine, http=http, policy=policy(CAP, budget_per_min=11))


def test_pg_an_authorization_that_expired_by_the_database_clock_is_refused(engine):
    prepare(engine, lifetime_s=1)
    assert wait_until(lambda: sql(engine, "SELECT clock_timestamp() >= expires_at FROM network_authorization")[0][0])
    refused_with(Code.EXPIRED, engine)


def test_pg_authorization_rows_are_never_rewritten_by_a_session(engine):
    prepare(engine)
    rows = sql(engine, "SELECT * FROM network_authorization ORDER BY capability, epoch")
    events = sql(engine, "SELECT count(*) FROM network_authorization_event")
    with opened(engine) as (session, _wire):
        get(session)
        get(session)
    assert sql(engine, "SELECT * FROM network_authorization ORDER BY capability, epoch") == rows
    assert sql(engine, "SELECT count(*) FROM network_authorization_event") == events


def test_pg_another_capability_works_independently_and_keeps_its_own_marker(engine):
    prepare(engine)
    register(engine, GECKO)
    activate(engine, ref(GECKO))
    with opened(engine) as (spot, _ws), opened(engine, cap=GECKO) as (gecko, _wg):
        get(spot)
        get(gecko)
        assert marker(engine)[1] == 1 and marker(engine, GECKO)[1] == 1
        assert marker(engine)[0] != marker(engine, GECKO)[0]
        revoke_pg(engine, rev(GECKO))
        with pytest.raises(CapabilityGateRefused):
            get(gecko)
        assert get(spot).status == 200  # revoking one capability leaves the other authorized


# ---------- restrictions ----------

@pytest.mark.parametrize("status, headers, error, kind", [
    (429, {"Retry-After": "90"}, RateLimited, RATE),
    (429, {"Retry-After": "abc"}, RateLimited, RATE),
    (429, {}, RateLimited, RATE),
    (418, {}, ProviderBanned, BAN),
    (451, {}, GeoRestricted, GEO),
], ids=["429-valid", "429-unreadable", "429-absent", "418", "451"])
def test_pg_a_restriction_is_saved_before_cleanup_and_persists_after_close(engine, status, headers, error, kind):
    prepare(engine)
    before_rows = others(engine)
    with opened(engine, lambda r: httpx.Response(status, headers=headers)) as (session, wire):
        with pytest.raises(error) as caught:
            get(session)
        assert caught.value.request_sent is True and wire.calls == [PATH]
        manual, ban, cooldown, strikes, saved_kind, saved_status, *_ = restriction(engine)  # before any cleanup
        assert (saved_kind, saved_status) == (kind.value, status) and session.finish_status is S.NOT_FINISHED
        assert strikes == (0 if status == 451 else 1)  # a manual block adds no strike
        if status == 429:
            assert manual is False and ban is None and cooldown is not None  # the policy floors are 60 s and up
        elif status == 418:
            assert manual is False and ban is not None
        else:
            assert manual is True
        assert marker(engine)[1] == 1  # the marker is not changed by the record
        assert session._state.phase is SessionPhase.ACTIVE  # a restriction is a failed request, not a broken session
        saved = restriction(engine)
        session.close()
        assert session.finish_status is S.RELEASED and marker(engine)[0] is None  # FAILED releases the marker
        assert restriction(engine) == saved  # the restriction outlives the session
    with opened(engine, lambda r: httpx.Response(200, json={})) as (later, w2):
        with pytest.raises(ProviderError) as refused:  # the persisted restriction is obeyed by a brand-new session
            get(later)
        assert isinstance(refused.value, error) and refused.value.request_sent is False and w2.calls == []
    assert others(engine) == before_rows


def test_pg_a_later_attempt_never_shortens_or_repeats_a_restriction_and_a_new_episode_adds_a_strike(engine):
    prepare(engine)
    with opened(engine, lambda r: httpx.Response(429, headers={"Retry-After": "3600"})) as (session, _w):
        with pytest.raises(RateLimited):
            get(session)
        first = restriction(engine)
        with pytest.raises(RateLimited) as again:
            get(session)  # refused by the saved cooldown: nothing is sent and nothing is rewritten
        assert again.value.request_sent is False and restriction(engine) == first
    clear_cooldown(engine)
    with opened(engine, lambda r: httpx.Response(429, headers={"Retry-After": "60"})) as (second, _w2):
        with pytest.raises(RateLimited):
            get(second)
        assert restriction(engine)[3] == 2  # a new episode is a second strike


# ---------- cleanup ----------

def test_pg_an_unused_session_closes_with_not_held_and_changes_nothing(engine):
    prepare(engine)
    before = state(engine)
    with opened(engine) as (session, wire):
        session.close()
        assert session.cleanup_complete and session.finish_status is S.NOT_HELD and wire.calls == []
        assert state(engine) == before and marker(engine) == (None, 0, None)


def test_pg_a_successful_session_keeps_its_marker_under_the_interim_unknown_accounting(engine):
    prepare(engine)
    with opened(engine) as (session, _wire):
        assert get(session).status == 200
        held, before = marker(engine), state(engine)
        session.close()
        # cleanup_complete means the sequence ended, NOT that the marker was released
        assert session.cleanup_complete and session.finish_status is S.KEPT_UNKNOWN
        assert marker(engine) == held and state(engine) == before  # no UPDATE at all: not even updated_at moved


def test_pg_a_success_does_not_reset_strikes_under_the_interim_accounting(engine):
    prepare(engine)
    with opened(engine, lambda r: httpx.Response(429, headers={"Retry-After": "60"})) as (limited, _w):
        with pytest.raises(RateLimited):
            get(limited)
    clear_cooldown(engine)
    assert restriction(engine)[3] == 1
    with opened(engine) as (session, _wire):
        assert get(session).status == 200
        session.close()
        assert session.finish_status is S.KEPT_UNKNOWN and restriction(engine)[3] == 1


def test_pg_an_ordinary_http_error_is_failed_and_releases_the_owned_marker_with_the_epoch_kept(engine):
    prepare(engine)
    with opened(engine, lambda r: httpx.Response(400, json={"code": -1, "msg": "bad"})) as (session, wire):
        with pytest.raises(ProviderError) as caught:
            get(session)
        assert caught.value.request_sent is True and wire.calls == [PATH]
        assert marker(engine)[1] == 1 and marker(engine)[0] is not None  # held until cleanup
        strikes = state(engine)[3]
        session.close()
        assert session.finish_status is S.RELEASED
        holder, epoch, until = marker(engine)
        assert (holder, until) == (None, None) and epoch == 1  # the epoch counter stays
        assert state(engine)[3] == strikes == 0 and tuple(state(engine))[:3] == (False, None, None)


def test_pg_a_marker_that_was_taken_over_is_not_owned_and_is_never_cleared_by_the_old_session(engine):
    prepare(engine)
    with opened(engine, lambda r: httpx.Response(400, json={"code": -1, "msg": "bad"})) as (old, _wo):
        with pytest.raises(ProviderError):
            get(old)
        expire(engine)
        with opened(engine) as (new, _wn):
            get(new)
            held = marker(engine)
            old.close()
            assert old.finish_status is S.NOT_OWNED and marker(engine) == held


def test_pg_closing_twice_finishes_once_and_a_with_block_error_still_cleans_up(engine):
    prepare(engine)
    with opened(engine) as (session, _wire):
        gate_spy, close_spy = spy(session)
        get(session)
        session.close()
        session.close()
        assert len(gate_spy.calls) == 1 and len(close_spy.calls) == 1
    expire(engine)  # the first session kept its marker (interim rule): let it lapse before a new holder
    with opened(engine) as (second, _w2):
        with pytest.raises(KeyError):
            with second:
                get(second)
                raise KeyError("caller error")  # propagates unchanged
        assert second.cleanup_complete and second.finish_status is S.KEPT_UNKNOWN
        with pytest.raises(SessionClosed):
            get(second)
