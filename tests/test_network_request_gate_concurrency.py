# ruff: noqa: F811
"""CapabilityRequestGate under PostgreSQL concurrency and failure (M2-C8e-5e-B). Test-only: tradeplat is unchanged.

Part 1 is offline (this file's own hygiene). Part 2 uses the guarded disposable PostgreSQL fixture and is skipped
locally without TEST_POSTGRES_URL: a local run does NOT show it to pass. Nothing here touches the network.

How the races are built. `race` holds the capability's provider_state row on another connection, starts every call on
its own thread, waits (bounded) until PostgreSQL shows them queued on that row, then releases it. Which call commits
first is NEVER assumed: it is read back from the outcomes and the committed state, and each test names the
serializations
it accepts and asserts the invariants of the one that happened. Nothing is ordered by a pause.
"""
import ast
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path

import pytest

from tests.test_network_authorization_concurrency import failing_commit, lost_acknowledgement, seed_all, waiting
from tests.test_network_authorization_contract import D2
from tests.test_network_authorization_repository import activate, ref, rev, revoke_pg, rotate, seed, sql
from tests.test_network_deployment_concurrency import hold, wait_until
from tests.test_network_request_gate import (  # noqa: F401  (engine is a fixture)
    CAP,
    CAPS,
    HOLDER,
    OTHER,
    PATH,
    Code,
    engine,
    live,
    marker,
    prepare,
)
from tests.test_network_request_gate_record import ABSENT, RATE, restriction, valid
from tradeplat.market_data import _network_repository_txn as txn
from tradeplat.market_data import provider_gate as legacy
from tradeplat.market_data.network_capabilities import Capability
from tradeplat.market_data.network_request_gate import CapabilityGateRefused, GateFinishStatus
from tradeplat.market_data.provider_state import SessionLost
from tradeplat.market_data.providers.base import (
    GateOutcome,
    GeoRestricted,
    ProviderBanned,
    ProviderGateUnavailable,
    RateLimited,
)

S = GateFinishStatus
OK = GateOutcome.SUCCESS
GECKO, WS = Capability.COINGECKO_REST_METADATA, Capability.BINANCE_WS_NOTIFY
SPOT = "binance_spot"


# ======================= part 1: offline hygiene of this file =======================

def test_this_module_neither_sleeps_nor_touches_the_network():
    source = Path(__file__).read_text(encoding="utf-8")
    for needle in ("sle" + "ep(", "ht" + "tpx", "soc" + "ket", "req" + "uests", "url" + "lib"):
        assert needle not in source, needle  # ordering comes from the lock queue, never from a pause


def test_every_marker_or_restriction_statement_of_this_module_names_its_provider_row():
    tree = ast.parse(Path(__file__).read_text(encoding="utf-8"))
    bare = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and getattr(node.func, "id", None) == "sql":
            text = "".join(c.value for a in node.args[:2] for c in ast.walk(a)
                           if isinstance(c, ast.Constant) and isinstance(c.value, str))
            if ("UPDATE provider" + "_state") in text or ("DELETE FROM provider" + "_state") in text:  # noqa: S608
                if "WHERE provider" not in text:
                    bare.append(node.lineno)
    assert bare == []  # an unscoped write would also hit the other capabilities' rows (the C8e-5d-C-B1 lesson)


# ======================= part 2: real PostgreSQL (CI only) =======================

@pytest.fixture
def patient(monkeypatch):
    """Lock waits long enough for a slow runner, still bounded (lock timeout < statement timeout). Test-only bounds."""
    monkeypatch.setattr(txn, "LOCK_TIMEOUT_MS", 6000)
    monkeypatch.setattr(txn, "STATEMENT_TIMEOUT_MS", 9000)


@contextmanager
def limits(monkeypatch, **values):
    with monkeypatch.context() as m:
        for name, value in values.items():
            m.setattr(txn, name, value)
        yield


def race(engine, calls, row=SPOT):
    """Run the calls truly concurrently against one provider row and return every outcome (exceptions included), in
    the order the calls were given. The row is held until PostgreSQL shows the calls queued; that wait is bounded and
    best effort, because a call that never reaches the row must not hang the test."""
    def run(fn):
        try:
            return fn()
        except Exception as exc:  # noqa: BLE001  (the test inspects the exact type)
            return exc
    with ThreadPoolExecutor(len(calls)) as pool:
        with hold(engine, row):
            futures = [pool.submit(run, fn) for fn in calls]
            wait_until(lambda: waiting(engine) >= len(calls), 8.0)
        return [f.result(timeout=40) for f in futures]


def expire(engine):
    sql(engine, "UPDATE provider_state SET in_flight_until = clock_timestamp() - interval '1 second' "
                "WHERE provider = 'binance_spot' AND in_flight_holder IS NOT NULL")  # a complete holder/until pair


def owned(engine, holder=HOLDER, epoch=1):
    return marker(engine)[:2] == (holder, epoch)


def authorized_everywhere(engine):
    seed_all(engine)
    for cap in CAPS:
        activate(engine, ref(cap))


# ---------- check ----------

def test_pg_two_gates_checking_one_capability_at_once_leave_exactly_one_owner(engine):
    prepare(engine)
    a, b = live(engine, holder_id=HOLDER), live(engine, holder_id=OTHER)
    out = race(engine, [lambda: a.check(PATH), lambda: b.check(PATH)])
    assert sorted(o is None for o in out) == [False, True]  # either serialization: exactly one wins
    winner, loser = (a, out[1]) if out[0] is None else (b, out[0])
    assert isinstance(loser, ProviderGateUnavailable) and not isinstance(loser, CapabilityGateRefused)
    assert owned(engine, HOLDER if winner is a else OTHER, 1)
    assert a.ended is False and b.ended is False  # a refused check is recoverable


def test_pg_checks_on_the_three_capabilities_at_once_each_take_only_their_own_marker(engine):
    authorized_everywhere(engine)
    gates = {cap: live(engine, cap, holder_id=HOLDER) for cap in CAPS}
    barrier = threading.Barrier(len(CAPS))

    def go(cap):
        barrier.wait(10)
        gates[cap].check(PATH)
    with ThreadPoolExecutor(len(CAPS)) as pool:
        for f in [pool.submit(go, cap) for cap in CAPS]:
            assert f.result(timeout=40) is None
    assert all(marker(engine, cap)[:2] == (HOLDER, 1) for cap in CAPS)


def test_pg_one_gate_object_checked_from_many_threads_keeps_one_epoch(engine):
    prepare(engine)
    gate = live(engine, holder_id=HOLDER)
    with ThreadPoolExecutor(4) as pool:
        for f in [pool.submit(gate.check, PATH) for _ in range(8)]:
            assert f.result(timeout=40) is None
    assert owned(engine) and gate.ended is False  # same-holder renewal: the epoch never moves


def test_pg_an_old_holder_checking_while_a_new_holder_takes_over_loses_in_either_order(engine):
    prepare(engine)
    old, new = live(engine, holder_id=HOLDER), live(engine, holder_id=OTHER)
    old.check(PATH)
    expire(engine)
    out = race(engine, [lambda: old.check(PATH), lambda: new.check(PATH)])
    assert isinstance(out[0], SessionLost) and out[1] is None  # an expired marker is never renewed by its old holder
    assert owned(engine, OTHER, 2) and old.ended is True and new.ended is False
    new.check(PATH)
    with pytest.raises(SessionLost):
        old.check(PATH)


def test_pg_a_first_activation_racing_a_check_is_seen_by_the_check_in_either_serialization(engine):
    seed(engine)
    gate = live(engine, holder_id=HOLDER)
    out = race(engine, [lambda: gate.check(PATH), lambda: activate(engine, ref())])
    assert not isinstance(out[1], Exception)
    assert len(sql(engine, "SELECT 1 FROM network_authorization WHERE capability = :c", c=CAP.value)) == 1
    if out[0] is None:  # the activation committed first
        assert owned(engine)
    else:  # the check first: there was nothing to authorize yet, and no marker was written
        assert isinstance(out[0], CapabilityGateRefused)
        assert out[0].code in (Code.MISSING_AUTHORIZATION, Code.MISSING_POLICY)
        assert marker(engine) == (None, 0, None)
        gate.check(PATH)  # the next attempt sees the activation
        assert owned(engine)


@pytest.mark.parametrize("change, code", [
    (lambda e: revoke_pg(e, rev()), Code.REVOKED), (lambda e: rotate(e, D2), Code.WRONG_DEPLOYMENT)],
    ids=["revocation", "rotation"])
def test_pg_a_revocation_or_a_rotation_racing_a_check_gives_one_of_the_two_serializations(engine, change, code):
    prepare(engine)
    gate = live(engine, holder_id=HOLDER)
    out = race(engine, [lambda: gate.check(PATH), lambda: change(engine)])
    assert not isinstance(out[1], Exception)
    if out[0] is None:  # the check committed first: it held a valid marker for an authorization that was still valid
        assert owned(engine)
    else:  # the change first: no marker may be acquired afterwards
        assert isinstance(out[0], CapabilityGateRefused) and out[0].code is code and marker(engine) == (None, 0, None)
    with pytest.raises(CapabilityGateRefused) as later:  # in both orders the change is now in force
        gate.check(PATH)
    assert later.value.code is code


@pytest.mark.parametrize("column, value, kind", [
    ("manual_block", "true", GeoRestricted), ("ban_until", "clock_timestamp() + interval '5 minutes'", ProviderBanned),
    ("cooldown_until", "clock_timestamp() + interval '5 minutes'", RateLimited)])
def test_pg_a_restriction_racing_a_check_gives_one_of_the_two_serializations(engine, column, value, kind):
    prepare(engine)
    gate = live(engine, holder_id=HOLDER)

    def restrict():
        sql(engine, f"UPDATE provider_state SET {column} = {value} "  # noqa: S608
                    "WHERE provider = 'binance_spot'")
    out = race(engine, [lambda: gate.check(PATH), restrict])
    assert not isinstance(out[1], Exception)
    if out[0] is None:
        assert owned(engine)
    else:
        assert isinstance(out[0], kind) and marker(engine) == (None, 0, None)
    with pytest.raises(kind):  # restrictions come before the marker for everybody, holder included
        gate.check(PATH)


# ---------- record ----------

@pytest.mark.parametrize("change", ["revocation", "rotation"])
def test_pg_a_record_racing_a_revocation_or_a_rotation_is_saved_in_either_serialization(engine, change):
    prepare(engine)
    gate = live(engine, holder_id=HOLDER)
    gate.check(PATH)
    held = marker(engine)
    other = (lambda: revoke_pg(engine, rev())) if change == "revocation" else (lambda: rotate(engine, D2))
    out = race(engine, [lambda: gate.record(RATE, 429, ABSENT), other])
    assert out[0] is None and not isinstance(out[1], Exception)  # an observed 429 is never dropped
    assert restriction(engine)[3] == 1 and restriction(engine)[2] is not None
    assert marker(engine) == held  # record never touches the marker


def test_pg_a_record_racing_a_manual_block_keeps_the_block_and_the_marker(engine):
    prepare(engine)
    gate = live(engine, holder_id=HOLDER)
    gate.check(PATH)
    held = marker(engine)

    def block():
        sql(engine, "UPDATE provider_state SET manual_block = true WHERE provider = 'binance_spot'")
    out = race(engine, [lambda: gate.record(RATE, 429, ABSENT), block])
    assert out[0] is None and not isinstance(out[1], Exception)
    assert restriction(engine)[0] is True and marker(engine) == held


def test_pg_concurrent_records_count_one_episode_and_a_shorter_wait_never_shortens(engine):
    prepare(engine)
    a, b = live(engine), live(engine)
    out = race(engine, [lambda: a.record(RATE, 429, valid(60)), lambda: b.record(RATE, 429, valid(600))])
    assert out == [None, None]
    _, _, cooldown, strikes, *_ = restriction(engine)
    assert strikes == 1 and cooldown is not None  # the second record saw the first one active: no second strike
    live(engine).record(RATE, 429, valid(60))  # a later, shorter report
    after = restriction(engine)
    assert after[3] == 1 and after[2] >= cooldown  # never shortened


def test_pg_a_check_racing_a_record_from_another_session_never_changes_marker_ownership(engine):
    prepare(engine)
    holder, other = live(engine, holder_id=HOLDER), live(engine, holder_id=OTHER)
    holder.check(PATH)
    out = race(engine, [lambda: holder.check(PATH), lambda: other.record(RATE, 429, ABSENT)])
    assert out[1] is None
    assert out[0] is None or isinstance(out[0], RateLimited)  # the record first: the renewal sees the cooldown
    assert owned(engine) and restriction(engine)[3] == 1


# ---------- finish ----------

def test_pg_finish_racing_an_expired_marker_takeover_never_clears_the_new_holder(engine):
    prepare(engine)
    old, new = live(engine, holder_id=HOLDER), live(engine, holder_id=OTHER)
    old.check(PATH)
    expire(engine)
    out = race(engine, [lambda: old.finish(OK), lambda: new.check(PATH)])
    assert out == [None, None]
    assert old.finish_status is S.NOT_OWNED and owned(engine, OTHER, 2)


def test_pg_finish_racing_a_foreign_acquisition_gives_one_of_the_two_serializations(engine):
    prepare(engine)
    a, b = live(engine, holder_id=HOLDER), live(engine, holder_id=OTHER)
    a.check(PATH)
    out = race(engine, [lambda: a.finish(OK), lambda: b.check(PATH)])
    assert out[0] is None and a.finish_status is S.RELEASED  # the owner always releases what it owns
    if out[1] is None:  # the release committed first: the other holder took the free marker
        assert owned(engine, OTHER, 2)
    else:  # the foreign check first: it was refused by the live marker, which was then released
        assert isinstance(out[1], ProviderGateUnavailable) and marker(engine)[:2] == (None, 1)


@pytest.mark.parametrize("change", ["revocation", "rotation"])
def test_pg_finish_racing_a_revocation_or_a_rotation_still_releases(engine, change):
    prepare(engine)
    gate = live(engine, holder_id=HOLDER)
    gate.check(PATH)
    other = (lambda: revoke_pg(engine, rev())) if change == "revocation" else (lambda: rotate(engine, D2))
    out = race(engine, [lambda: gate.finish(OK), other])
    assert out[0] is None and not isinstance(out[1], Exception)
    assert gate.finish_status is S.RELEASED and marker(engine) == (None, 1, None)  # cleanup needs no authorization


def test_pg_finish_racing_a_record_never_loses_the_restriction_or_resets_its_strikes(engine):
    prepare(engine)
    gate, other = live(engine, holder_id=HOLDER), live(engine)
    gate.check(PATH)
    out = race(engine, [lambda: gate.finish(OK), lambda: other.record(RATE, 429, ABSENT)])
    assert out == [None, None] and gate.finish_status is S.RELEASED
    assert restriction(engine)[3] == 1 and restriction(engine)[2] is not None  # SUCCESS never erases a restriction
    assert marker(engine)[0] is None


def test_pg_the_legacy_gate_and_the_capability_gate_racing_for_the_shared_marker_leave_one_owner(engine):
    prepare(engine)
    new = live(engine, holder_id=HOLDER)
    old = legacy.PostgresRequestGate(engine)
    out = race(engine, [lambda: new.check(PATH), lambda: old.check("/p")])
    assert sorted(o is None for o in out) == [False, True]
    assert isinstance(next(o for o in out if o is not None), ProviderGateUnavailable)
    assert marker(engine)[1] == 1 and marker(engine)[0] is not None


# ---------- uncertain COMMIT: before persistence, and acknowledgement lost ----------

FAULTS = pytest.mark.parametrize("fault", [failing_commit, lost_acknowledgement], ids=["before_commit", "ack_lost"])
LEAKS = ("select", "provider_state", "postgresql", "password", "://", "psycopg")


def clean(error):
    shown = (str(error) + repr(error)).lower()
    assert not [needle for needle in LEAKS if needle in shown]


@FAULTS
def test_pg_an_uncertain_check_commit_ends_the_session_and_is_never_retried(engine, fault):
    prepare(engine)
    gate = live(engine, holder_id=HOLDER)
    with fault(engine), pytest.raises(ProviderGateUnavailable) as caught:
        gate.check(PATH)
    clean(caught.value)
    persisted = marker(engine)
    assert persisted[:2] == ((None, 0) if fault is failing_commit else (HOLDER, 1))  # read from a separate connection
    assert gate.ended is True
    with pytest.raises(SessionLost):
        gate.check(PATH)
    with pytest.raises(ProviderGateUnavailable):
        gate.record(RATE, 429, ABSENT)  # a broken session saves nothing
    assert marker(engine) == persisted and restriction(engine)[3] == 0
    gate.finish(OK)
    assert gate.finish_status is S.SKIPPED_BROKEN and marker(engine) == persisted


@FAULTS
def test_pg_an_uncertain_record_commit_breaks_the_session_and_is_never_retried(engine, fault):
    prepare(engine)
    gate = live(engine, holder_id=HOLDER)
    gate.check(PATH)
    held = marker(engine)
    with fault(engine), pytest.raises(ProviderGateUnavailable) as caught:
        gate.record(RATE, 429, ABSENT)
    clean(caught.value)
    strikes = restriction(engine)[3]
    assert strikes == (0 if fault is failing_commit else 1) and marker(engine) == held
    assert gate.ended is True
    with pytest.raises(ProviderGateUnavailable):
        gate.record(RATE, 429, ABSENT)
    assert restriction(engine)[3] == strikes  # no second attempt reached the database
    gate.finish(OK)
    assert gate.finish_status is S.SKIPPED_BROKEN and marker(engine) == held  # the marker expires by itself


@FAULTS
def test_pg_an_uncertain_finish_commit_is_failed_even_when_the_marker_was_released(engine, fault):
    prepare(engine)
    gate = live(engine, holder_id=HOLDER)
    gate.check(PATH)
    with fault(engine):
        gate.finish(OK)  # never raises
    assert gate.finish_status is S.FAILED
    assert marker(engine)[0] == (HOLDER if fault is failing_commit else None)  # what the database really holds
    after = marker(engine)
    gate.finish(OK)  # terminal: nothing is retried
    assert gate.finish_status is S.FAILED and marker(engine) == after
    with pytest.raises(SessionLost):
        gate.check(PATH)
    with pytest.raises(ProviderGateUnavailable):
        gate.record(RATE, 429, ABSENT)


# ---------- database failures under real contention ----------

LIMITS = pytest.mark.parametrize(
    "bounds", [{"LOCK_TIMEOUT_MS": 300}, {"LOCK_TIMEOUT_MS": 6000, "STATEMENT_TIMEOUT_MS": 300}],
    ids=["lock_timeout", "statement_timeout"])


@LIMITS
def test_pg_a_check_that_times_out_is_a_recoverable_refusal(engine, monkeypatch, bounds):
    prepare(engine)
    gate = live(engine, holder_id=HOLDER)
    with limits(monkeypatch, **bounds), hold(engine, SPOT), pytest.raises(ProviderGateUnavailable) as caught:
        gate.check(PATH)
    clean(caught.value)
    assert not isinstance(caught.value, CapabilityGateRefused) and gate.ended is False
    assert marker(engine) == (None, 0, None)  # nothing was saved
    gate.check(PATH)  # the same session may try again once the row is free
    assert owned(engine)


@LIMITS
def test_pg_a_record_that_times_out_breaks_the_session_for_good(engine, monkeypatch, bounds):
    prepare(engine)
    gate = live(engine, holder_id=HOLDER)
    with limits(monkeypatch, **bounds), hold(engine, SPOT), pytest.raises(ProviderGateUnavailable) as caught:
        gate.record(RATE, 429, ABSENT)
    clean(caught.value)
    assert gate.ended is True and restriction(engine)[3] == 0
    with pytest.raises(ProviderGateUnavailable):
        gate.record(RATE, 429, ABSENT)  # the caller must not send again, and nothing is retried
    assert restriction(engine)[3] == 0


@LIMITS
def test_pg_a_finish_that_times_out_is_failed_without_raising_and_the_marker_stays(engine, monkeypatch, bounds):
    prepare(engine)
    gate = live(engine, holder_id=HOLDER)
    gate.check(PATH)
    held = marker(engine)
    with limits(monkeypatch, **bounds), hold(engine, SPOT):
        gate.finish(OK)
    assert gate.finish_status is S.FAILED and gate.ended is True and marker(engine) == held


# ---------- restart and recovery: nothing is inherited from process memory ----------

def test_pg_a_restart_after_an_uncertain_check_commit_waits_out_the_possibly_saved_marker(engine):
    prepare(engine)
    first = live(engine, holder_id=HOLDER)
    with lost_acknowledgement(engine), pytest.raises(ProviderGateUnavailable):
        first.check(PATH)
    assert owned(engine)  # saved, although the session was told nothing
    second = live(engine, holder_id=OTHER)  # the restarted process: a new object with a new holder id
    with pytest.raises(ProviderGateUnavailable) as caught:
        second.check(PATH)
    assert not isinstance(caught.value, CapabilityGateRefused) and owned(engine)
    expire(engine)
    second.check(PATH)
    assert owned(engine, OTHER, 2)


@pytest.mark.parametrize("change, kind", [
    ("revocation", CapabilityGateRefused), ("rotation", CapabilityGateRefused), ("ban", ProviderBanned)])
def test_pg_a_restarted_gate_sees_what_was_committed_while_the_old_one_held_the_marker(engine, change, kind):
    prepare(engine)
    old = live(engine, holder_id=HOLDER)
    old.check(PATH)
    held = marker(engine)
    if change == "revocation":
        revoke_pg(engine, rev())
    elif change == "rotation":
        rotate(engine, D2)
    else:
        sql(engine, "UPDATE provider_state SET ban_until = clock_timestamp() + interval '5 minutes' "
                    "WHERE provider = 'binance_spot'")
    with pytest.raises(kind) as caught:
        live(engine, holder_id=OTHER).check(PATH)
    if change != "ban":
        assert caught.value.code is (Code.REVOKED if change == "revocation" else Code.WRONG_DEPLOYMENT)
    assert marker(engine) == held  # a refused attempt writes nothing, and the old marker is neither renewed nor cleared


# ---------- capability isolation ----------

def test_pg_revoking_one_capability_leaves_the_others_authorized_and_their_markers_alone(engine):
    authorized_everywhere(engine)
    gates = {cap: live(engine, cap, holder_id=HOLDER) for cap in CAPS}
    for gate in gates.values():
        gate.check(PATH)
    markers = {cap: marker(engine, cap) for cap in CAPS}
    revoke_pg(engine, rev(GECKO))
    for cap, gate in gates.items():
        if cap is GECKO:
            with pytest.raises(CapabilityGateRefused) as caught:
                gate.check(PATH)
            assert caught.value.code is Code.REVOKED
        else:
            gate.check(PATH)  # no authorization is inherited from, or lost to, a neighbour
    assert marker(engine, GECKO) == markers[GECKO]


def test_pg_a_broken_session_on_one_capability_does_not_end_the_others(engine):
    authorized_everywhere(engine)
    ws, gecko = live(engine, WS, holder_id=HOLDER), live(engine, GECKO, holder_id=HOLDER)
    with lost_acknowledgement(engine), pytest.raises(ProviderGateUnavailable):
        ws.check(PATH)
    gecko.check(PATH)
    assert ws.ended is True and gecko.ended is False
    assert marker(engine, GECKO)[:2] == (HOLDER, 1) and marker(engine, WS)[:2] == (HOLDER, 1)


def test_pg_a_restriction_and_a_finish_on_one_capability_leave_the_others_untouched(engine):
    authorized_everywhere(engine)
    spot, gecko = live(engine, holder_id=HOLDER), live(engine, GECKO, holder_id=HOLDER)
    spot.check(PATH)
    gecko.check(PATH)
    before = (restriction(engine, GECKO), marker(engine, GECKO), restriction(engine, WS), marker(engine, WS))
    spot.record(RATE, 429, valid(120))
    spot.finish(OK)
    assert before == (restriction(engine, GECKO), marker(engine, GECKO), restriction(engine, WS), marker(engine, WS))


# ---------- lock graph: a bounded mixed workload ----------

def test_pg_a_bounded_mixed_workload_over_all_capabilities_completes_without_a_stuck_operation(engine, patient,
                                                                                               record_property):
    authorized_everywhere(engine)
    pairs = {cap: [live(engine, cap, holder_id=h) for h in (HOLDER, OTHER)] for cap in CAPS}
    before = sql(engine, "SELECT deadlocks FROM pg_stat_database WHERE datname = current_database()")[0][0]
    successes: list[Capability] = []  # list.append is atomic: a check that returned normally committed its marker

    def session(cap, index):
        def run():
            gate = pairs[cap][index]
            for _ in range(4):
                try:
                    gate.check(PATH)
                    successes.append(cap)
                except (ProviderGateUnavailable, RateLimited):  # refusals, a cooldown and lost sessions: all valid
                    pass
            if index == 1:
                gate.record(RATE, 429, ABSENT)  # accounting needs no authorization: it must always be saved
            gate.finish(OK)
        return run
    jobs = [session(cap, i) for cap in CAPS for i in (0, 1)]

    def revoke():
        revoke_pg(engine, rev(GECKO))  # one row

    def rotation():
        rotate(engine, D2)  # all three rows, in the fixed order
    jobs += [revoke, rotation]
    with ThreadPoolExecutor(len(jobs)) as pool:
        for future in [pool.submit(job) for job in jobs]:
            assert future.result(timeout=90) is None  # an unexpected exception or a stuck call fails the test
    after = sql(engine, "SELECT deadlocks FROM pg_stat_database WHERE datname = current_database()")[0][0]
    record_property("deadlocks_during_the_run", int(after) - int(before))  # diagnostic only, never the proof
    assert waiting(engine) == 0
    assert sql(engine, "SELECT count(*) FROM provider_state") == [(3,)]
    # at most one owner per capability (one row) and never half a marker
    assert sql(engine, "SELECT provider FROM provider_state "
                       "WHERE (in_flight_holder IS NULL) <> (in_flight_until IS NULL)") == []
    # no gate reported success without a committed marker: the epoch counter of every capability that had one is >= 1
    for cap in set(successes):
        assert marker(engine, cap)[1] >= 1
    # no authorization epoch moved or fell back
    assert sql(engine, "SELECT capability, max(epoch), count(*) FROM network_authorization GROUP BY capability "
                       "ORDER BY capability") == sorted((cap.value, 1, 1) for cap in CAPS)
    # the rotation created the expected new highest deployment generation
    assert sql(engine, "SELECT count(*) FROM network_deployment") == [(2,)]
    assert sql(engine, "SELECT deployment_id FROM network_deployment ORDER BY generation DESC LIMIT 1") == [(D2,)]
    # the revocation is recorded exactly once and is still effective
    assert sql(engine, "SELECT capability, epoch FROM network_authorization_event WHERE action = 'REVOKE'") == [
        (GECKO.value, 1)]
    with pytest.raises(CapabilityGateRefused):
        live(engine, GECKO).check(PATH)
    # no restriction disappeared: every capability's recorder saved exactly one episode and finish kept it
    for cap in CAPS:
        manual, _, cooldown, strikes, *_ = restriction(engine, cap)
        assert strikes == 1 and cooldown is not None and manual is False
