# ruff: noqa: F811
"""Scoped sessions racing on a REAL PostgreSQL gate (M2-C8f-D-C-C-B). Test-only: tradeplat is unchanged.

Part 1 is offline (this file's own hygiene). Part 2 builds NetworkSession objects through _open_mock_session with a real
Engine, the real gate and an httpx.MockTransport. It uses the guarded disposable PostgreSQL fixture, so it is skipped
locally without TEST_POSTGRES_URL: a local run does NOT show it to pass. Nothing here touches a network.

How the races are built. `race` (the existing helper) holds the capability's provider_state row on another connection,
starts every call on its own thread, waits (bounded) until PostgreSQL shows them queued, then releases it. Which call
commits first is NEVER assumed: it is read back from the outcomes and the committed state, and each test names the
serializations it accepts and asserts the invariants of the one that happened. The wire counter (every request that
reached the MockTransport) proves send or no send. A real interleaving cannot be forced this way, only queued, so no
claim here is stronger than the evidence.

Provenance tags in the comments: CI-PROVEN (an existing gate test passed on PostgreSQL in CI), SOURCE (read from the
production source, not yet run on PostgreSQL), ASSUMED (neither).
"""
import ast
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from pathlib import Path

import httpx
import pytest
from sqlalchemy import event, text

from tests.test_network_authorization_concurrency import check_history
from tests.test_network_authorization_contract import D2
from tests.test_network_authorization_repository import activate, ref, rev, revoke_pg, rotate, sql
from tests.test_network_deployment_concurrency import wait_until
from tests.test_network_request_gate import (  # noqa: F401  (engine is a fixture)
    CAP,
    CAPS,
    PATH,
    engine,
    marker,
    others,
    prepare,
)
from tests.test_network_request_gate_concurrency import authorized_everywhere, race, waiting
from tests.test_network_request_gate_record import restriction
from tests.test_network_session_postgres import clean, expire, get, ok, opened
from tests.test_network_session_postgres_faults import (  # noqa: F401  (observer is a fixture)
    RowHold,
    nth_commit,
    observer,
)
from tests.test_network_session_requests import Call, Hold
from tradeplat.market_data.network_permission_contract import PermissionRefusalCode as Code
from tradeplat.market_data.network_request_gate import CapabilityGateRefused, GateFinishStatus
from tradeplat.market_data.network_session import SessionClosed, SessionEndedDuringRequest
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
SPOT = "binance_spot"
HERE = Path(__file__)
PRODUCTION = HERE.parents[1] / "tradeplat"


# ======================= part 1: offline hygiene of this file =======================

def test_this_module_neither_sleeps_nor_names_a_real_host_or_a_real_transport():
    source = HERE.read_text(encoding="utf-8")
    for needle in ("sle" + "ep(", "soc" + "ket", "import req" + "uests", "from req" + "uests",
                   "url" + "lib", "HTTP" + "Transport(", "binance" + ".com", "coin" + "gecko.com"):
        assert needle not in source, needle  # ordering comes from the lock queue, never from a pause


def test_every_provider_state_write_of_this_module_is_scoped_to_its_provider_row():
    tree = ast.parse(HERE.read_text(encoding="utf-8"))
    bare, seen = [], 0
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and getattr(node.func, "id", None) == "sql":
            body = "".join(c.value for a in node.args[:2] for c in ast.walk(a)
                           if isinstance(c, ast.Constant) and isinstance(c.value, str))
            if ("UPDATE provider" + "_state") in body or ("DELETE FROM provider" + "_state") in body:  # noqa: S608
                seen += 1
                if "WHERE provider" not in body:
                    bare.append(node.lineno)
    assert bare == [] and seen >= 1


def test_no_thread_wait_of_this_module_is_unbounded():
    tree = ast.parse(HERE.read_text(encoding="utf-8"))
    unbounded = [node.lineno for node in ast.walk(tree)
                 if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                 and node.func.attr in {"result", "join", "wait"} and not node.args and not node.keywords]
    assert unbounded == []


def test_no_production_file_imports_the_test_helpers():
    offenders = [str(p) for p in PRODUCTION.rglob("*.py")
                 if any(line.lstrip().startswith(("from tests", "import tests")) for line in
                        p.read_text(encoding="utf-8").splitlines())]
    assert offenders == []


# ======================= part 2: real PostgreSQL (CI only) =======================

def holder_of(session):
    return session._gate._holder  # SOURCE: the gate's own generated holder id (the builder takes none)


def invariants(obs):
    """What must hold after every scenario, whatever the interleaving was."""
    check_history(obs)  # CI-PROVEN: gapless epochs, one audit row per new record, no orphan revocation, ordered gens
    assert sql(obs, "SELECT count(*) FROM provider_state WHERE (in_flight_holder IS NULL) <> "
                    "(in_flight_until IS NULL)") == [(0,)]  # ASSUMED: a marker is always a complete holder/until pair


def both_orders(out, change_index=1):
    """The change must have succeeded in every serialization; returns the session's outcome."""
    assert not isinstance(out[change_index], Exception), out[change_index]
    return out[1 - change_index]


# ---------- concurrent holders ----------

def test_pg_two_sessions_racing_for_one_capability_leave_exactly_one_holder(engine, observer):
    prepare(engine)
    before = others(observer)
    with opened(engine) as (a, wa), opened(engine) as (b, wb):
        out = race(engine, [lambda: get(a), lambda: get(b)])
        failures = [o for o in out if isinstance(o, Exception)]
        assert len(failures) == 1  # CI-PROVEN (gate level): either serialization, exactly one wins
        win, lose = (a, b) if not isinstance(out[0], Exception) else (b, a)
        wire_win, wire_lose = (wa, wb) if win is a else (wb, wa)
        loser = failures[0]
        assert isinstance(loser, ProviderGateUnavailable) and not isinstance(loser, CapabilityGateRefused)
        assert loser.request_sent is False and wire_lose.calls == [] and wire_win.calls == [PATH]
        clean(loser)
        holder, epoch, _until = marker(observer)
        assert holder == holder_of(win) and holder != holder_of(lose) and epoch == 1
        assert lose._gate.ended is False and lose._state.phase is SessionPhase.ACTIVE  # the loser is reusable
    assert others(observer) == before
    invariants(observer)


def test_pg_three_capabilities_at_once_each_take_only_their_own_marker(engine, observer):
    authorized_everywhere(engine)
    barrier = threading.Barrier(len(CAPS), timeout=10)
    with ExitStack() as stack:
        sessions = {cap: stack.enter_context(opened(engine, cap=cap)) for cap in CAPS}

        def go(cap):
            barrier.wait(10)
            return get(sessions[cap][0])
        with ThreadPoolExecutor(len(CAPS)) as pool:
            futures = {cap: pool.submit(go, cap) for cap in CAPS}
            assert all(f.result(timeout=40).status == 200 for f in futures.values())
        holders = set()
        for cap, (session, wire) in sessions.items():
            holder, epoch, _until = marker(observer, cap)
            assert holder == holder_of(session) and epoch == 1 and wire.calls == [PATH]  # CI-PROVEN gate level
            holders.add(holder)
        assert len(holders) == len(CAPS)
    invariants(observer)


# ---------- takeover and restart ----------

def test_pg_an_expired_marker_raced_by_its_old_holder_and_a_new_one_always_ends_with_the_new_one(engine, observer):
    prepare(engine)
    with opened(engine) as (old, _wo), opened(engine) as (new, wn):
        get(old)
        expire(engine)
        out = race(engine, [lambda: get(old), lambda: get(new)])
        # CI-PROVEN (gate level): in either order an expired marker is never renewed by its old holder
        assert isinstance(out[0], SessionLost) and out[1].status == 200 and wn.calls == [PATH]
        held = marker(observer)
        assert held[0] == holder_of(new) and held[1] == 2
        assert old._state.phase is SessionPhase.BROKEN and old._state.broken_reason is BreakReason.GATE_ENDED
        assert old.cleanup_complete and old.finish_status is S.KEPT_UNKNOWN  # never a release
        with pytest.raises(SessionClosed):
            get(old)
        assert marker(observer) == held  # the new holder's marker is untouched
    invariants(observer)


def test_pg_marker_epochs_only_increase_across_successive_takeovers(engine, observer):
    prepare(engine)
    epochs, holders = [], []
    for _ in range(4):
        with opened(engine) as (session, _wire):
            get(session)
            holder, epoch, _until = marker(observer)
            assert holder == holder_of(session)
            epochs.append(epoch)
            holders.append(holder)
            expire(engine)  # the session is closed at the end of the block and keeps its (expired) marker
    assert epochs == [1, 2, 3, 4] and len(set(holders)) == 4  # CI-PROVEN: the epoch counter is never reused
    invariants(observer)


def test_pg_a_restart_waits_out_the_abandoned_marker_then_takes_over_and_the_old_session_cannot_touch_it(engine,
                                                                                                         observer):
    prepare(engine)
    with opened(engine) as (abandoned, _wa), opened(engine) as (restarted, wr):
        get(abandoned)  # the process "dies" here: this session is never closed by the test
        first = marker(observer)
        with pytest.raises(ProviderGateUnavailable) as caught:
            get(restarted)
        assert not isinstance(caught.value, CapabilityGateRefused) and wr.calls == [] and marker(observer) == first
        expire(engine)
        assert get(restarted).status == 200
        holder, epoch, until = marker(observer)
        assert holder == holder_of(restarted) and holder != first[0] and epoch == first[1] + 1
        with pytest.raises(SessionLost):
            get(abandoned)  # the old session can neither renew nor release the new holder's marker
        assert marker(observer) == (holder, epoch, until)
        abandoned.close()  # a late close writes nothing
        assert marker(observer) == (holder, epoch, until) and abandoned.finish_status is S.KEPT_UNKNOWN
    invariants(observer)


# ---------- authorization races (both serializations accepted) ----------

def test_pg_a_request_racing_a_revocation_is_sent_only_if_its_check_committed_first(engine, observer):
    prepare(engine)
    with opened(engine) as (session, wire):
        out = race(engine, [lambda: get(session), lambda: revoke_pg(engine, rev())])
        outcome = both_orders(out)
        if isinstance(outcome, Exception):  # the revocation committed first
            assert isinstance(outcome, CapabilityGateRefused) and outcome.code is Code.REVOKED  # CI-PROVEN
            assert outcome.request_sent is False and wire.calls == [] and marker(observer) == (None, 0, None)
        else:  # the check committed first: a request past its committed check may complete
            assert outcome.status == 200 and wire.calls == [PATH] and marker(observer)[0] == holder_of(session)
        assert sql(observer, "SELECT capability, epoch FROM network_authorization_event") == [(CAP.value, 1)]
        sent = len(wire.calls)
        with pytest.raises(CapabilityGateRefused) as later:  # in both orders the revocation is now in force
            get(session)
        assert later.value.code is Code.REVOKED and len(wire.calls) == sent
    invariants(observer)


def test_pg_a_request_racing_a_deployment_rotation_is_sent_only_if_its_check_committed_first(engine, observer):
    prepare(engine)
    with opened(engine) as (session, wire):
        out = race(engine, [lambda: get(session), lambda: rotate(engine, D2)])
        outcome = both_orders(out)
        if isinstance(outcome, Exception):  # the rotation committed first: the expected identity is stale
            assert isinstance(outcome, CapabilityGateRefused) and outcome.code is Code.WRONG_DEPLOYMENT  # CI-PROVEN
            assert wire.calls == [] and marker(observer) == (None, 0, None)
        else:
            assert outcome.status == 200 and wire.calls == [PATH] and marker(observer)[0] == holder_of(session)
        generations = [int(str(r[0])) for r in sql(observer, "SELECT generation FROM network_deployment")]
        assert sorted(generations) == [1, 2]  # the rotation committed in every serialization
        sent = len(wire.calls)
        with pytest.raises(CapabilityGateRefused) as later:
            get(session)
        assert later.value.code is Code.WRONG_DEPLOYMENT and len(wire.calls) == sent
    invariants(observer)


def test_pg_a_request_racing_a_newer_activation_is_never_refused_and_uses_the_highest_epoch_afterwards(engine,
                                                                                                       observer):
    prepare(engine)
    with opened(engine) as (session, wire):
        out = race(engine, [lambda: get(session), lambda: activate(engine, ref(epoch=2))])
        outcome = both_orders(out)
        # the same deployment and policy stay current, so either epoch authorizes this request (SOURCE)
        assert not isinstance(outcome, Exception) and outcome.status == 200 and wire.calls == [PATH]
        rows = sql(observer, "SELECT epoch, deployment_id, policy_hash FROM network_authorization "
                             "WHERE capability = :c ORDER BY epoch", c=CAP.value)
        assert [r[0] for r in rows] == [1, 2] and rows[0][1:] == rows[1][1:]  # same deployment and compiled policy
        assert get(session).status == 200 and len(wire.calls) == 2  # the next check reads the committed highest epoch
        revoke_pg(engine, rev(epoch=2))
        with pytest.raises(CapabilityGateRefused) as later:  # no fallback to the older, still unrevoked epoch 1
            get(session)
        assert later.value.code is Code.REVOKED and len(wire.calls) == 2
    invariants(observer)


def test_pg_a_request_racing_a_manual_block_is_sent_only_if_its_check_committed_first(engine, observer):
    prepare(engine)

    def block():
        # CI-PROVEN pattern (gate race test)
        sql(engine, "UPDATE provider_state SET manual_block = true WHERE provider = 'binance_spot'")
    try:
        with opened(engine) as (session, wire):
            out = race(engine, [lambda: get(session), block])
            outcome = both_orders(out)
            if isinstance(outcome, Exception):  # the block committed first: the typed restriction, not a gate refusal
                assert isinstance(outcome, GeoRestricted) and not isinstance(outcome, ProviderGateUnavailable)
                assert outcome.request_sent is False and wire.calls == [] and marker(observer) == (None, 0, None)
            else:
                assert outcome.status == 200 and wire.calls == [PATH] and marker(observer)[0] == holder_of(session)
            sent = len(wire.calls)
            with pytest.raises(GeoRestricted):  # restrictions come before the marker, for the holder too (CI-PROVEN)
                get(session)
            assert len(wire.calls) == sent
    finally:
        # the deliberate change is undone here, not only by the fixture's final reset (provider-scoped)
        sql(engine, "UPDATE provider_state SET manual_block = false WHERE provider = 'binance_spot'")
    assert tuple(restriction(observer))[:4] == (False, None, None, 0)
    invariants(observer)


# ======================= record and finish races (C8f-D-C-C-C-B) =======================
# The handler is held by an Event, so the order "check, then the change, then the record" is fixed by construction and
# needs no race. Only the finish tests use race(), and they accept every serialization the persisted state allows.

def reply(status, retry=None):
    headers = {"Retry-After": str(retry)} if retry else {}
    return lambda _request: httpx.Response(status, headers=headers)


def bad(_request):
    return httpx.Response(400, json={"code": -1, "msg": "bad"})  # a FAILED aggregate: a later finish really releases


@contextmanager
def started(session, hold):
    """A request on its own thread, parked inside the handler (after its committed check). The hold is always
    released and the thread always joined, so a failing test never leaves a thread or a connection behind."""
    call = Call(lambda: get(session))
    call.start()
    try:
        assert hold.entered.wait(10)
        yield call
    finally:
        hold.release.set()
        call.finish()


def change_of(kind, engine):
    return (lambda: revoke_pg(engine, rev())) if kind == "revocation" else (lambda: rotate(engine, D2))


def change_committed(observer, kind):
    if kind == "revocation":
        assert sql(observer, "SELECT capability, epoch FROM network_authorization_event") == [(CAP.value, 1)]
    else:
        assert sorted(int(str(r[0])) for r in sql(observer, "SELECT generation FROM network_deployment")) == [1, 2]


def restore_block(engine):
    sql(engine, "UPDATE provider_state SET manual_block = false WHERE provider = 'binance_spot'")


@pytest.mark.parametrize(("status", "retry", "exc", "kind", "code"), [
    (429, 90, RateLimited, "revocation", Code.REVOKED),
    (418, None, ProviderBanned, "rotation", Code.WRONG_DEPLOYMENT),
], ids=["429_after_revocation", "418_after_rotation"])
def test_pg_a_restriction_is_saved_even_when_authorization_changed_while_the_request_was_in_flight(
        engine, observer, status, retry, exc, kind, code):
    prepare(engine)
    hold = Hold(reply(status, retry))
    with opened(engine, hold) as (session, wire):
        with started(session, hold) as call:
            held = marker(observer)
            assert held[0] == holder_of(session)
            change_of(kind, engine)()  # committed while the handler is parked: nothing blocks it
        change_committed(observer, kind)
        assert type(call.error) is exc and call.error.request_sent is True  # CI-PROVEN gate level: record needs no auth
        _manual, ban, cooldown, strikes, *_ = restriction(observer)
        assert strikes == 1 and (cooldown if status == 429 else ban) is not None
        assert marker(observer) == held  # record never touches ownership
        sent = len(wire.calls)
        if status == 418:  # CI-PROVEN (run 49168746529): the client remembers a ban and refuses before the gate
            with pytest.raises(ProviderBanned) as local:
                get(session)
            assert type(local.value) is ProviderBanned and local.value.request_sent is False
            assert len(wire.calls) == sent and marker(observer) == held
            probe = opened(engine)  # a fresh session has no in-process ban, so the gate is consulted
        else:
            probe = None
        with ExitStack() as stack:
            target, probe_wire = stack.enter_context(probe) if probe else (session, wire)
            with pytest.raises(CapabilityGateRefused) as later:  # SOURCE: the verifier names the authorization first
                get(target)  # ASSUMED on PostgreSQL for the fresh 418 session (precedence over the persisted ban)
            assert type(later.value) is CapabilityGateRefused and later.value.code is code
            assert later.value.request_sent is False and len(probe_wire.calls) == (sent if probe is None else 0)
            assert marker(observer) == held  # refused before marker acquisition: ownership untouched
    invariants(observer)


def test_pg_a_451_keeps_the_manual_block_added_meanwhile_and_adds_no_strike(engine, observer):
    prepare(engine)
    hold = Hold(reply(451))
    try:
        with opened(engine, hold) as (session, wire):
            with started(session, hold) as call:
                held = marker(observer)
                sql(engine, "UPDATE provider_state SET manual_block = true WHERE provider = 'binance_spot'")
            assert type(call.error) is GeoRestricted and call.error.request_sent is True
            row = restriction(observer)
            assert row[0] is True and row[3] == 0 and marker(observer) == held  # D-C-B: a 451 adds no strike
            sent = len(wire.calls)
            with pytest.raises(GeoRestricted):
                get(session)
            assert len(wire.calls) == sent
    finally:
        restore_block(engine)
    assert restriction(observer)[0] is False and restriction(observer)[3] == 0
    invariants(observer)


def test_pg_two_overlapping_429s_count_one_episode_and_the_longer_wait_survives(engine, observer):
    prepare(engine)
    slow, fast = Hold(reply(429, 60)), Hold(reply(429, 600))
    with opened(engine, slow) as (a, wa), opened(engine, fast) as (b, wb):
        with started(a, slow) as call_a:
            expire(engine)  # a's marker is gone: b takes over while a's request is still on the wire
            with started(b, fast) as call_b:
                held = marker(observer)
                assert held[0] == holder_of(b) and held[1] == 2
                slow.release.set()
                fast.release.set()  # both records now run; which commits first is read back, never assumed
        assert type(call_a.error) is RateLimited and type(call_b.error) is RateLimited
        assert call_a.error.request_sent is True and call_b.error.request_sent is True
        assert restriction(observer)[3] == 1  # CI-PROVEN gate level: one episode, one strike
        assert sql(observer, "SELECT cooldown_until > clock_timestamp() + interval '400 seconds' FROM provider_state "
                             "WHERE provider = 'binance_spot'") == [(True,)]  # ASSUMED: 600 s is not clamped below 400
        assert marker(observer) == held  # neither record changed ownership
        sent = (len(wa.calls), len(wb.calls))
        for session in (a, b):
            with pytest.raises(RateLimited) as refused:
                get(session)
            assert type(refused.value) is RateLimited and refused.value.request_sent is False
        assert (len(wa.calls), len(wb.calls)) == sent
    invariants(observer)


def test_pg_a_displaced_holder_still_records_its_429_without_touching_the_new_holders_marker(engine, observer):
    prepare(engine)
    hold = Hold(reply(429, 90))
    with opened(engine, hold) as (old, _wo), opened(engine) as (new, wn):
        with started(old, hold) as call:
            expire(engine)
            assert get(new).status == 200 and wn.calls == [PATH]
            held = marker(observer)
            assert held[0] == holder_of(new) and held[1] == 2
        assert type(call.error) is RateLimited and call.error.request_sent is True  # CI-PROVEN gate level
        assert restriction(observer)[3] == 1 and marker(observer) == held
        with pytest.raises(RateLimited) as refused:  # the new holder is now refused by the restriction, correctly
            get(new)
        assert type(refused.value) is RateLimited and refused.value.request_sent is False
        assert wn.calls == [PATH]
    invariants(observer)


# ---------- finish races: a FAILED aggregate (HTTP 400) makes close() really try to release ----------

def failed_once(session):
    with pytest.raises(ProviderError):
        get(session)
    assert marker_held(session)


def marker_held(session):
    return session._gate.ended is False  # SOURCE: a 400 leaves the gate usable and the marker in place


def test_pg_finish_of_an_already_expired_marker_is_not_owned_in_either_order(engine, observer):
    prepare(engine)
    with opened(engine, bad) as (old, _wo), opened(engine) as (new, wn):
        failed_once(old)
        expire(engine)
        out = race(engine, [old.close, lambda: get(new)])
        assert out[0] is None and not isinstance(out[1], Exception) and wn.calls == [PATH]
        assert old.finish_status is S.NOT_OWNED  # CI-PROVEN gate level, whichever serialization happened
        held = marker(observer)
        assert held[0] == holder_of(new) and held[1] == 2  # the new holder's marker is intact
    invariants(observer)


def test_pg_finish_of_a_live_marker_raced_by_a_foreign_session_always_releases(engine, observer):
    prepare(engine)
    with opened(engine, bad) as (owner, _wo), opened(engine) as (other, wn):
        failed_once(owner)
        out = race(engine, [owner.close, lambda: get(other)])
        assert out[0] is None and owner.finish_status is S.RELEASED  # the owner releases what it owns, always
        if not isinstance(out[1], Exception):  # the release committed first, then the other took the free marker
            assert wn.calls == [PATH] and marker(observer)[:2] == (holder_of(other), 2)
        else:  # the foreign check came first and was refused by the still-live marker
            assert isinstance(out[1], ProviderGateUnavailable) and not isinstance(out[1], CapabilityGateRefused)
            assert out[1].request_sent is False and wn.calls == [] and marker(observer)[:2] == (None, 1)
    invariants(observer)


@pytest.mark.parametrize("kind", ["revocation", "rotation"])
def test_pg_finish_racing_a_revocation_or_a_rotation_still_releases(engine, observer, kind):
    prepare(engine)
    with opened(engine, bad) as (session, _w):
        failed_once(session)
        out = race(engine, [session.close, change_of(kind, engine)])
        assert out[0] is None and not isinstance(out[1], Exception)
        change_committed(observer, kind)
        assert session.finish_status is S.RELEASED and marker(observer) == (None, 1, None)  # no authorization needed
    invariants(observer)


def test_pg_finish_racing_a_manual_block_releases_and_keeps_the_block(engine, observer):
    prepare(engine)

    def block():
        sql(engine, "UPDATE provider_state SET manual_block = true WHERE provider = 'binance_spot'")
    try:
        with opened(engine, bad) as (session, _w):
            failed_once(session)
            out = race(engine, [session.close, block])
            assert out[0] is None and not isinstance(out[1], Exception)
            assert session.finish_status is S.RELEASED and marker(observer) == (None, 1, None)
            assert restriction(observer)[0] is True  # finish never clears a restriction
    finally:
        restore_block(engine)
    assert restriction(observer)[0] is False
    invariants(observer)


def test_pg_a_displaced_holders_finish_racing_the_new_holders_record_loses_nothing(engine, observer):
    prepare(engine)
    hold = Hold(reply(429, 90))
    with opened(engine, bad) as (old, _wo), opened(engine, hold) as (new, _wn):
        failed_once(old)
        expire(engine)
        with started(new, hold) as call:
            held = marker(observer)
            assert held[0] == holder_of(new) and held[1] == 2

            def release_and_wait():
                hold.release.set()
                return call.finish()
            out = race(engine, [old.close, release_and_wait])
            assert out[0] is None and not isinstance(out[1], Exception)
        assert old.finish_status is S.NOT_OWNED and type(call.error) is RateLimited
        assert restriction(observer)[3] == 1  # the record survived, and the stale finish wrote nothing
        assert marker(observer) == held
    invariants(observer)


# ======================= in-flight boundary and close races (C8f-D-C-C-C-C) =======================

class Tap:
    """Logs and (when asked) fails the two cleanup steps of ONE session. The real client close and the real gate
    finish still run unless a failure was requested, so the database effects are the real ones."""

    def __init__(self, session):
        self.log, self.close_threads, self.finish_threads = [], [], []
        self.before_finish = self.finish_raises = self.close_raises = None
        gate, transport = session._gate, session._transport
        real_finish, real_close = gate.finish, transport.close

        def finish(outcome):
            self.log.append("finish")
            self.finish_threads.append(threading.get_ident())
            if self.before_finish is not None:
                self.before_finish()
            if self.finish_raises is not None:
                raise self.finish_raises
            real_finish(outcome)

        def close():
            self.log.append("client-close")
            self.close_threads.append(threading.get_ident())
            real_close()
            if self.close_raises is not None:
                raise self.close_raises
        gate.finish, transport.close = finish, close


NOWAIT = text("SELECT provider FROM provider_state WHERE provider = 'binance_spot' FOR UPDATE NOWAIT")


def test_pg_while_a_request_is_on_the_wire_no_row_lock_or_open_transaction_is_held(engine, observer):
    prepare(engine)
    hold = Hold(ok)
    pids: list[int] = []

    def note(dbapi_connection, _record):
        pids.append(dbapi_connection.info.backend_pid)  # ASSUMED: psycopg 3 has the pid as a plain attribute
    engine.dispose()  # so that every connection of this session is created AFTER the listener and is recorded
    event.listen(engine, "connect", note)
    try:
        with opened(engine, hold) as (session, wire), nth_commit(engine, None, "before") as seen:
            with started(session, hold) as call:
                parked = len(seen)
                with observer.connect() as probe:  # PRIMARY evidence: the row can be taken without waiting
                    probe.execute(NOWAIT)
                    probe.rollback()
                assert pids  # the session really opened a connection of its own
                rows = sql(observer, "SELECT pid, state FROM pg_stat_activity WHERE pid = ANY(:p)", p=list(pids))
                assert rows  # positive control: the view shows at least one of them, or this test proves nothing
                assert all(state != "idle in transaction" for _pid, state in rows)  # corroboration only
                assert marker(observer)[0] == holder_of(session)  # the check committed before the wire
                revoke_pg(engine, rev())  # committed while the request is on the wire; nothing blocks it
            assert call.error is None and call.result.status == 200 and wire.calls == [PATH]  # delivered
            assert parked == 1  # ASSUMED: exactly one commit (the check) happened before the handler was reached
            with pytest.raises(CapabilityGateRefused) as later:  # the NEXT request sees the new state
                get(session)
            assert later.value.code is Code.REVOKED and wire.calls == [PATH]
    finally:
        event.remove(engine, "connect", note)
    invariants(observer)


@pytest.mark.parametrize("kind", ["ok", "429"])
def test_pg_close_while_a_request_is_parked_defers_both_cleanup_steps_to_the_request_thread(engine, observer, kind):
    prepare(engine)
    hold = Hold(ok if kind == "ok" else reply(429, 90))
    with opened(engine, hold) as (session, wire):
        tap, strikes_seen = Tap(session), []
        tap.before_finish = lambda: strikes_seen.append(restriction(observer)[3])
        with started(session, hold) as call:
            held = marker(observer)
            session.close()  # returns at once
            assert session.terminated and not session.cleanup_complete
            assert tap.log == [] and marker(observer) == held  # neither the client close nor the finish yet
        assert tap.log == ["client-close", "finish"]  # SOURCE + offline CI: in this order, once each
        assert tap.close_threads == tap.finish_threads == [call.tid] and session.cleanup_complete
        if kind == "ok":  # the result is withheld; interim accounting keeps the marker (never a release)
            assert type(call.error) is SessionEndedDuringRequest and call.error.request_sent is True
            assert session.finish_status is S.KEPT_UNKNOWN and marker(observer) == held
        else:  # the record ran BEFORE the finish, then the FAILED aggregate released the marker
            assert type(call.error) is RateLimited and call.error.request_sent is True
            assert strikes_seen == [1] and session.finish_status is S.RELEASED
            assert restriction(observer)[3] == 1 and marker(observer)[:2] == (None, 1)
        session.close()
        assert tap.log == ["client-close", "finish"]  # a later close claims nothing
        assert wire.calls == [PATH]
    invariants(observer)


def test_pg_two_simultaneous_closes_clean_up_once_and_the_second_never_waits(engine, observer):
    prepare(engine)
    with opened(engine, bad) as (session, _w):
        failed_once(session)
        tap, entered, release = Tap(session), threading.Event(), threading.Event()

        def park():
            entered.set()
            assert release.wait(10)
        tap.before_finish = park
        first, second = Call(session.close), Call(session.close)
        try:
            first.start()
            assert entered.wait(10)  # the first caller claimed the cleanup and is inside finish
            second.start()
            second.finish()  # it must return while the first is still parked
            assert second.error is None and tap.log == ["client-close", "finish"] and not session.cleanup_complete
        finally:
            release.set()
            first.finish()
        assert first.error is None and session.cleanup_complete and session.terminated
        assert session.finish_status is S.RELEASED and marker(observer)[:3] == (None, 1, None)
        session.close()
        assert tap.log == ["client-close", "finish"]  # one client close, one finish, ever
    invariants(observer)


def test_pg_close_while_the_record_is_blocked_on_the_row_records_first_and_then_finishes_once(engine, observer):
    prepare(engine)
    row = RowHold(engine, SPOT)

    def holding(request):
        row.take()  # between the committed check and the record: the record must queue behind it
        return reply(429, 90)(request)
    with opened(engine, holding) as (session, wire):
        tap = Tap(session)
        call = Call(lambda: get(session))
        call.start()
        try:
            assert wait_until(lambda: waiting(observer) >= 1, 10.0)  # the record is queued on the row
            session.close()  # returns at once; nothing is cleaned up while the request still runs
            assert session.terminated and not session.cleanup_complete and tap.log == []
        finally:
            row.release()
            call.finish()
        assert type(call.error) is RateLimited and call.error.request_sent is True
        assert tap.log == ["client-close", "finish"] and tap.finish_threads == [call.tid]
        assert restriction(observer)[3] == 1 and session.finish_status is S.RELEASED  # the record committed first
        assert marker(observer)[:2] == (None, 1) and wire.calls == [PATH]
    invariants(observer)


def test_pg_close_while_an_http_400_is_parked_cleans_up_once_on_the_request_thread(engine, observer):
    prepare(engine)
    hold = Hold(bad)
    with opened(engine, hold) as (session, wire):
        tap = Tap(session)
        with started(session, hold) as call:
            session.close()
            assert tap.log == [] and not session.cleanup_complete
        assert type(call.error) is ProviderError and call.error.request_sent is True  # exact: no subclass
        assert tap.log == ["client-close", "finish"] and tap.finish_threads == [call.tid]
        assert session.finish_status is S.RELEASED and marker(observer)[:3] == (None, 1, None)
        assert wire.calls == [PATH]
    invariants(observer)


# ---------- cleanup failures ----------

def test_pg_a_cleanup_failure_on_the_request_path_never_replaces_the_request_error(engine, observer):
    prepare(engine)
    hold = Hold(bad)
    with opened(engine, hold) as (session, wire):
        tap = Tap(session)
        tap.finish_raises = RuntimeError("SECRET cleanup failure")
        with started(session, hold) as call:
            held = marker(observer)
            session.close()
        assert type(call.error) is ProviderError and "SECRET" not in repr(call.error)  # the request's own error wins
        assert session.terminated and session.cleanup_complete and tap.log == ["client-close", "finish"]
        assert marker(observer) == held  # the hook failed before the real finish: nothing was released
        session.close()
        with pytest.raises(SessionClosed):
            get(session)
        assert tap.log == ["client-close", "finish"] and wire.calls == [PATH]  # no retry, no reopening, no send
    invariants(observer)


def test_pg_a_cleanup_failure_on_a_direct_close_raises_once_and_the_session_stays_closed(engine, observer):
    prepare(engine)
    with opened(engine, bad) as (session, wire):
        failed_once(session)
        held = marker(observer)
        tap = Tap(session)
        tap.finish_raises = RuntimeError("SECRET cleanup failure")
        with pytest.raises(RuntimeError) as caught:  # SOURCE + offline CI: the direct path propagates it
            session.close()
        assert caught.value is tap.finish_raises
        assert session.terminated and session.cleanup_complete and marker(observer) == held
        session.close()  # a second close returns quietly: nothing is claimed again
        with pytest.raises(SessionClosed):
            get(session)
        assert tap.log == ["client-close", "finish"] and wire.calls == [PATH]
    invariants(observer)


def test_pg_a_failing_client_close_still_lets_the_gate_finish_release(engine, observer):
    prepare(engine)
    with opened(engine, bad) as (session, _w):
        failed_once(session)
        tap = Tap(session)
        tap.close_raises = RuntimeError("SECRET client failure")
        session.close()  # the client failure is logged by class and never raised
        assert tap.log == ["client-close", "finish"] and session.cleanup_complete
        assert session.finish_status is S.RELEASED and marker(observer)[:3] == (None, 1, None)
    invariants(observer)
