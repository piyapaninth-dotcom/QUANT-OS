"""PostgreSQL concurrency and failure verification of authorization activation, revocation, status and reconciliation
(M2-C8e-4d-D).

Test-only: no production code, schema or shared helper is touched. Every PostgreSQL test uses the guarded disposable
database (skipped locally without TEST_POSTGRES_URL, run in CI). Nothing waits without a bound: every lock wait is
limited by lock_timeout, every thread result by a finite timeout, every polling loop by a deadline.

Ordering is never proved with sleeps. A test that needs "A before B" holds the provider row on another connection,
starts A, waits until PostgreSQL itself shows A in the lock queue, then starts B and waits for that too: the queue is
first-in-first-out, so submission order is lock order. Tests that merely run actors together assert only what holds
for every interleaving. Finite tests are evidence, never a proof of deadlock freedom."""
import re
from collections.abc import Callable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

import pytest
from sqlalchemy import create_engine, event, text
from sqlalchemy.engine import Engine, make_url
from sqlalchemy.exc import OperationalError

from tests.test_network_authorization_contract import CAP, D1, D2, policy
from tests.test_network_authorization_reads import RR, pg_status, pinned, repository
from tests.test_network_authorization_repository import (
    NOT_PRISTINE,
    STATE_OF,
    activate,
    auth_rows,
    counts,
    event_rows,
    provider_rows,
    ref,
    rev,
    revoke_pg,
    rotate,
    seed,
    sql,
)
from tests.test_network_deployment_concurrency import (
    RESULT_TIMEOUT_S,
    capture,
    deadlocks,
    hold,
    hygienic,
    rotation_ids,
    run_together,
    wait_until,
)
from tests.test_network_policy_repository import Driver
from tradeplat.market_data import _network_repository_txn as txn
from tradeplat.market_data import network_authorization_repository as repo
from tradeplat.market_data.network_authorization_contract import (
    DatabaseUnavailable,
    Detail,
    LockTimeout,
    MissingAuthorization,
    OperationConflict,
    PolicyRegisterRef,
    Reconciled,
    RestrictionState,
    StatementTimeout,
    StatusCode,
    UnknownCommitOutcome,
    WrongDeployment,
)
from tradeplat.market_data.network_authorization_repository import NetworkAuthorizationRepository
from tradeplat.market_data.network_capabilities import Capability, DeploymentIdentity, policy_to_canonical
from tradeplat.market_data.network_deployment_repository import LOCK_ORDER
from tradeplat.market_data.network_policy_repository import NetworkPolicyRepository

SPOT = STATE_OF[CAP]  # the provider_state row every CAP writer locks
ACTIVATED, REVOKED = "network_authorization_activated", "network_authorization_revoked"


# ---------- helpers ----------

@pytest.fixture
def engine(postgres_db: str) -> Iterator[Engine]:
    e = create_engine(postgres_db, pool_size=24, max_overflow=8)
    with e.connect() as c:  # fail, never silently reset: every test starts from the three pristine rows
        names = [r[0] for r in c.execute(text("SELECT provider FROM provider_state ORDER BY provider"))]
        dirty = c.execute(text(f"SELECT provider FROM provider_state WHERE {NOT_PRISTINE}")).all()  # noqa: S608
        c.rollback()
    assert names == sorted(LOCK_ORDER) and dirty == [], (names, dirty)
    yield e
    e.dispose()  # before postgres_db downgrades the schema


@pytest.fixture
def patient(monkeypatch):
    """Lock waits long enough for a slow runner, still bounded (lock timeout < statement timeout)."""
    monkeypatch.setattr(txn, "LOCK_TIMEOUT_MS", 6000)
    monkeypatch.setattr(txn, "STATEMENT_TIMEOUT_MS", 9000)


def ok(value):
    """A call result that must not be an exception (threads return exceptions instead of raising them)."""
    assert not isinstance(value, Exception), repr(value)
    return value


def register(engine, cap: Capability) -> None:
    NetworkPolicyRepository(engine).register_policy(PolicyRegisterRef.of(policy_to_canonical(policy(cap))), "alice",
                                                    "seed")


def seed_all(engine) -> None:
    """One provisioned deployment (D1) and a registered policy for every capability."""
    seed(engine)
    for cap in Capability:
        if cap is not CAP:
            register(engine, cap)


def waiting(engine) -> int:
    """Backends of this database that PostgreSQL currently shows as blocked on a lock."""
    return int(sql(engine, "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() "
                           "AND wait_event_type = 'Lock' AND pid <> pg_backend_pid()")[0][0])


def in_order(engine, state: str, *calls: Callable[[], object]) -> list[object]:
    """Run the calls so that they take the provider row in exactly the given order: the row is held, each call is
    started only after the previous one is visibly waiting, then the row is released. Every outcome is returned."""
    futures: list[Future] = []
    with ThreadPoolExecutor(len(calls)) as pool, hold(engine, state):
        for call in calls:
            before = waiting(engine)

            def captured(fn: Callable[[], object] = call) -> object:
                try:
                    return fn()
                except Exception as exc:  # noqa: BLE001  (the test inspects the exact type)
                    return exc
            futures.append(pool.submit(captured))
            assert wait_until(lambda b=before: waiting(engine) > b, 8.0), "a call never entered the lock queue"
    return [f.result(timeout=RESULT_TIMEOUT_S) for f in futures]


def check_history(engine) -> None:
    """The invariants that hold after every scenario, whatever the interleaving was."""
    by_cap: dict[str, list[int]] = {}
    for cap, epoch in sql(engine, "SELECT capability, epoch FROM network_authorization ORDER BY capability, epoch"):
        by_cap.setdefault(cap, []).append(epoch)
    for cap, epochs in by_cap.items():
        assert epochs == list(range(1, len(epochs) + 1)), (cap, epochs)  # strictly increasing, gapless, no duplicate
    n_auth, n_events = sum(map(len, by_cap.values())), len(event_rows(engine))
    audits = dict(sql(engine, "SELECT action, count(*) FROM audit_log WHERE action IN (:a, :r) GROUP BY action",
                      a=ACTIVATED, r=REVOKED))
    assert audits.get(ACTIVATED, 0) == n_auth and audits.get(REVOKED, 0) == n_events  # one audit row per new record
    orphans = sql(engine, "SELECT count(*) FROM network_authorization_event e LEFT JOIN network_authorization a "
                          "ON a.capability = e.capability AND a.epoch = e.epoch WHERE a.epoch IS NULL")
    assert orphans == [(0,)]  # every revocation references a real authorization
    generations = [int(str(r[0])) for r in sql(engine, "SELECT generation FROM network_deployment ORDER BY generation")]
    assert generations == sorted(set(generations))  # deployment generations stay ordered and unique


def assert_pristine(engine) -> None:
    assert sql(engine, f"SELECT provider FROM provider_state WHERE {NOT_PRISTINE}") == []  # noqa: S608
    assert sql(engine, "SELECT count(*) FROM provider_state") == [(3,)]


def test_this_module_neither_sleeps_nor_touches_the_network():
    source = Path(__file__).read_text(encoding="utf-8")
    for needle in ("sle" + "ep(", "ht" + "tpx", "soc" + "ket", "req" + "uests", "url" + "lib"):
        assert needle not in source, needle  # ordering comes from the lock queue, never from a pause


# ---------- ordering: every pair is checked in BOTH serializations ----------
# 'serial' runs one call after the other, so each order is certain and always exercised. 'queued' runs them truly
# concurrently and only ATTEMPTS an order through the lock queue; nothing relies on PostgreSQL honouring it. Each test
# reads from the outcomes which serialization actually committed and asserts the invariants of THAT order.

MODES = pytest.mark.parametrize("mode", ["serial", "queued"])
A_FIRST = pytest.mark.parametrize("a_first", [True, False])


def pair(engine, mode: str, a_first: bool, a: Callable[[], object], b: Callable[[], object]) -> tuple[object, object]:
    """The outcomes of (a, b), submitted in the stated order."""
    calls = (a, b) if a_first else (b, a)
    results = [capture(c) for c in calls] if mode == "serial" else in_order(engine, SPOT, *calls)
    return (results[0], results[1]) if a_first else (results[1], results[0])


@MODES
@A_FIRST
def test_pg_a_revocation_and_an_activation_of_the_same_epoch_serialize_in_either_order(engine, patient,
                                                                                        record_property, mode, a_first):
    seed(engine)
    ok(activate(engine, ref()))
    before = provider_rows(engine)
    activated, revoked = pair(engine, mode, a_first, lambda: activate(engine, ref(epoch=2, reason="renew")),
                              lambda: revoke_pg(engine, rev(epoch=2)))
    assert ok(activated).created  # the activation never depends on the revocation
    got = pg_status(engine)
    assert got.highest_authorization.epoch == 2
    if isinstance(revoked, Exception):  # the revocation ran before epoch 2 existed: refused, nothing written for it
        assert isinstance(revoked, MissingAuthorization) and event_rows(engine) == []
        assert got.verdict.code is StatusCode.EFFECTIVE
        committed = "revocation-first"
    else:  # the activation committed first: the revocation revoked exactly the new epoch
        assert revoked.created and got.verdict.code is StatusCode.REVOKED
        assert [(r[0], r[1]) for r in event_rows(engine)] == [(CAP.value, 2)]
        committed = "activation-first"
    if mode == "serial":  # the forced order is certain
        assert committed == ("activation-first" if a_first else "revocation-first")
    record_property("committed_order", committed)
    assert [r[1] for r in auth_rows(engine)] == [1, 2] and provider_rows(engine) == before  # no duplicate epoch
    check_history(engine)


@MODES
@A_FIRST
def test_pg_a_revocation_of_the_old_epoch_and_the_next_activation_never_cross(engine, patient, mode, a_first):
    seed(engine)
    ok(activate(engine, ref()))
    before = provider_rows(engine)
    revoked, renewed = pair(engine, mode, a_first, lambda: revoke_pg(engine, rev(epoch=1)),
                            lambda: activate(engine, ref(epoch=2, reason="renew")))
    assert ok(revoked).created and ok(renewed).created  # independent whichever commits first
    got = pg_status(engine)
    assert got.verdict.code is StatusCode.EFFECTIVE and got.highest_authorization.epoch == 2
    assert got.highest_revocation is None  # the old event belongs to epoch 1 and is never applied to epoch 2
    assert [(r[0], r[1]) for r in event_rows(engine)] == [(CAP.value, 1)]
    assert [r[1] for r in auth_rows(engine)] == [1, 2] and provider_rows(engine) == before
    check_history(engine)


# ---------- concurrent revocations ----------

def test_pg_two_identical_revocations_create_one_event_and_one_audit_entry(engine, patient):
    seed(engine)
    ok(activate(engine, ref()))
    results = run_together(lambda: revoke_pg(engine, rev()), lambda: revoke_pg(engine, rev()))
    assert sorted(ok(r).created for r in results) == [False, True]
    assert len(event_rows(engine)) == 1
    check_history(engine)


def test_pg_two_revocations_of_one_epoch_with_different_intent_allow_exactly_one(engine, patient):
    seed(engine)
    ok(activate(engine, ref()))
    results = run_together(lambda: revoke_pg(engine, rev(reason="first")),
                           lambda: revoke_pg(engine, rev(operator="carol", reason="second")))
    assert sum(isinstance(r, OperationConflict) for r in results) == 1
    assert sum(not isinstance(r, Exception) for r in results) == 1
    assert len(event_rows(engine)) == 1
    check_history(engine)


def test_pg_revocations_of_different_epochs_each_reference_their_exact_epoch(engine, patient):
    seed(engine)
    ok(activate(engine, ref()))
    ok(activate(engine, ref(epoch=2, reason="renew")))
    results = run_together(lambda: revoke_pg(engine, rev(epoch=1)), lambda: revoke_pg(engine, rev(epoch=2)))
    assert all(ok(r).created for r in results)
    assert [(r[0], r[1]) for r in event_rows(engine)] == [(CAP.value, 1), (CAP.value, 2)]
    assert pg_status(engine).verdict.code is StatusCode.REVOKED  # the highest epoch is revoked: no fallback to epoch 1
    check_history(engine)


def test_pg_revocations_of_different_capabilities_do_not_leak_into_each_other(engine, patient):
    seed_all(engine)
    for cap in Capability:
        ok(activate(engine, ref(cap)))
    before = provider_rows(engine)
    one, two = Capability.BINANCE_REST_PUBLIC, Capability.COINGECKO_REST_METADATA
    results = run_together(lambda: revoke_pg(engine, rev(one)), lambda: revoke_pg(engine, rev(two)))
    assert all(ok(r).created for r in results)
    assert sorted(r[0] for r in event_rows(engine)) == sorted([one.value, two.value])
    codes = {cap: pg_status(engine, cap).verdict.code for cap in Capability}
    assert codes[one] is StatusCode.REVOKED and codes[two] is StatusCode.REVOKED
    assert codes[Capability.BINANCE_WS_NOTIFY] is StatusCode.EFFECTIVE  # the third capability inherits nothing
    assert provider_rows(engine) == before
    check_history(engine)


@MODES
@A_FIRST
def test_pg_an_activation_and_a_rotation_serialize_in_either_order(engine, patient, record_property, mode, a_first):
    seed(engine)
    base = counts(engine)
    activated, rotated = pair(engine, mode, a_first, lambda: activate(engine, ref()), lambda: rotate(engine, D2))
    assert ok(rotated)
    if isinstance(activated, Exception):  # the rotation committed first: the old identity is refused, nothing written
        assert isinstance(activated, WrongDeployment) and auth_rows(engine) == []
        assert counts(engine)["audit_log"] == base["audit_log"] + 1  # the rotation only
        assert ok(activate(engine, ref(deployment_id=D2), expected=D2)).created  # the current identity still works
        committed = "rotation-first"
    else:  # the activation committed first: it stays identifiable but is no longer current
        assert activated.created
        got = pg_status(engine, expected=D2)
        assert got.verdict.code is StatusCode.WRONG_DEPLOYMENT and got.verdict.record_exists
        assert got.highest_authorization.deployment_id == D1 and got.highest_deployment.deployment_id == D2
        found = repository(engine).reconcile_activation(ref())  # identified, nothing more
        assert (found.result.state, found.result.detail) == (Reconciled.FOUND, Detail.MATCH) and found.is_highest
        before = counts(engine)
        with pytest.raises(WrongDeployment):
            activate(engine, ref(epoch=2))  # a NEW epoch for the rotated-away identity is refused
        assert counts(engine) == before
        committed = "activation-first"
    if mode == "serial":
        assert committed == ("activation-first" if a_first else "rotation-first")
    record_property("committed_order", committed)
    check_history(engine)


@MODES
@A_FIRST
def test_pg_a_revocation_and_a_rotation_serialize_in_either_order_and_nothing_is_resurrected(engine, patient, mode,
                                                                                              a_first):
    seed(engine)
    ok(activate(engine, ref()))
    revoked, rotated = pair(engine, mode, a_first, lambda: revoke_pg(engine, rev()), lambda: rotate(engine, D2))
    assert ok(revoked).created and ok(rotated)  # a revocation is always permitted, rotation or not
    got = pg_status(engine, expected=D2)
    assert got.verdict.code is StatusCode.WRONG_DEPLOYMENT  # the deployment check precedes the revocation check
    assert got.highest_revocation is not None and got.highest_revocation.epoch == 1  # the event is still there
    found = repository(engine).reconcile_revocation(rev())
    assert (found.result.state, found.result.detail) == (Reconciled.FOUND, Detail.MATCH) and found.epoch_is_highest
    renewed = ok(activate(engine, ref(epoch=2, deployment_id=D2), expected=D2))  # a new epoch is a new activation
    assert renewed.created and pg_status(engine, expected=D2).verdict.code is StatusCode.EFFECTIVE
    assert [r[1] for r in auth_rows(engine)] == [1, 2] and len(event_rows(engine)) == 1  # epoch 1 stays revoked
    check_history(engine)


# ---------- unknown commit outcomes and reconciliation ----------

@contextmanager
def failing_commit(engine) -> Iterator[None]:
    """COMMIT fails before anything is persisted (the connection is lost first)."""
    def boom(conn):
        raise OperationalError("COMMIT", {}, Driver(None, "connection lost"))
    event.listen(engine, "commit", boom)
    try:
        yield
    finally:
        event.remove(engine, "commit", boom)


@contextmanager
def lost_acknowledgement(engine) -> Iterator[None]:
    """COMMIT succeeds on the server, then the acknowledgement is lost."""
    real = engine.dialect.do_commit

    def lost(dbapi_connection):
        real(dbapi_connection)
        raise OperationalError("COMMIT", {}, Driver(None, "acknowledgement lost"))
    with mock.patch.object(engine.dialect, "do_commit", lost):
        yield


def test_pg_an_activation_whose_commit_failed_reconciles_as_not_found_and_an_explicit_repeat_creates_one_epoch(engine):
    seed(engine)
    r = ref()
    with failing_commit(engine), pytest.raises(UnknownCommitOutcome) as caught:
        activate(engine, r)
    assert caught.value.ref is not None and caught.value.ref == r  # the exact reference, for reconciliation
    got = repository(engine).reconcile_activation(r)  # a successful authoritative read of an absent key
    assert (got.result.state, got.result.detail) == (Reconciled.NOT_FOUND, Detail.KEY_ABSENT)
    assert auth_rows(engine) == []  # nothing was retried automatically
    assert ok(activate(engine, r)).created and len(auth_rows(engine)) == 1  # the operator's explicit repeat
    clash = repository(engine).reconcile_activation(ref(reason="other"))  # the same key with other content
    assert clash.result.state is not Reconciled.FOUND and clash.result.detail is Detail.KEY_CONFLICT
    with pytest.raises(OperationConflict):
        activate(engine, ref(reason="other"))
    assert len(auth_rows(engine)) == 1
    check_history(engine)


def test_pg_an_activation_with_a_lost_acknowledgement_reconciles_as_found_and_a_repeat_adds_nothing(engine):
    seed(engine)
    r = ref()
    with lost_acknowledgement(engine), pytest.raises(UnknownCommitOutcome) as caught:
        activate(engine, r)
    assert caught.value.ref == r
    # FOUND means the persisted state matches the intent. It says nothing about which invocation wrote it.
    got = repository(engine).reconcile_activation(r)
    assert (got.result.state, got.result.detail) == (Reconciled.FOUND, Detail.MATCH)
    assert got.is_highest is True and got.revoked is False
    base = counts(engine)
    assert not ok(activate(engine, r)).created and counts(engine) == base  # no second epoch, no second audit row
    clash = repository(engine).reconcile_activation(ref(reason="other"))
    assert clash.result.state is not Reconciled.FOUND and clash.result.detail is Detail.KEY_CONFLICT
    with pytest.raises(OperationConflict):
        activate(engine, ref(reason="other"))
    assert counts(engine) == base
    check_history(engine)


def test_pg_a_revocation_whose_commit_failed_reconciles_as_not_found_and_an_explicit_repeat_creates_one_event(engine):
    seed(engine)
    ok(activate(engine, ref()))
    r = rev()
    with failing_commit(engine), pytest.raises(UnknownCommitOutcome) as caught:
        revoke_pg(engine, r)
    assert caught.value.ref == r
    got = repository(engine).reconcile_revocation(r)
    assert (got.result.state, got.result.detail) == (Reconciled.NOT_FOUND, Detail.KEY_ABSENT)
    assert got.authorization_exists is True  # the epoch it would revoke is there
    assert event_rows(engine) == []
    assert ok(revoke_pg(engine, r)).created and len(event_rows(engine)) == 1
    clash = repository(engine).reconcile_revocation(rev(reason="other"))
    assert clash.result.state is not Reconciled.FOUND and clash.result.detail is Detail.KEY_CONFLICT
    with pytest.raises(OperationConflict):
        revoke_pg(engine, rev(reason="other"))
    assert len(event_rows(engine)) == 1
    check_history(engine)


def test_pg_a_revocation_with_a_lost_acknowledgement_reconciles_as_found_and_a_repeat_adds_nothing(engine):
    seed(engine)
    ok(activate(engine, ref()))
    r = rev()
    with lost_acknowledgement(engine), pytest.raises(UnknownCommitOutcome) as caught:
        revoke_pg(engine, r)
    assert caught.value.ref == r
    got = repository(engine).reconcile_revocation(r)
    assert (got.result.state, got.result.detail) == (Reconciled.FOUND, Detail.MATCH) and got.epoch_is_highest
    base = counts(engine)
    assert not ok(revoke_pg(engine, r)).created and counts(engine) == base
    clash = repository(engine).reconcile_revocation(rev(reason="other"))
    assert clash.result.state is not Reconciled.FOUND and clash.result.detail is Detail.KEY_CONFLICT
    with pytest.raises(OperationConflict):
        revoke_pg(engine, rev(reason="other"))
    assert counts(engine) == base
    check_history(engine)


def test_pg_reconciliation_is_indeterminate_never_not_found_when_the_database_is_unreachable(postgres_db):
    bad = create_engine(make_url(postgres_db).set(port=1), connect_args={"connect_timeout": 2})
    try:
        for got in (repository(bad).reconcile_activation(ref()), repository(bad).reconcile_revocation(rev())):
            assert (got.result.state, got.result.detail) == (Reconciled.INDETERMINATE, Detail.UNAVAILABLE)
        with pytest.raises(DatabaseUnavailable) as caught:
            pg_status(bad)
        hygienic(caught.value)
    finally:
        bad.dispose()


# ---------- status and reconciliation read one snapshot ----------

def test_pg_a_status_read_during_an_activation_sees_only_the_old_epoch_and_the_next_call_the_new_one(engine,
                                                                                                    monkeypatch):
    seed(engine)
    ok(activate(engine, ref()))
    before = provider_rows(engine)
    opened = pinned(monkeypatch, lambda: activate(engine, ref(epoch=2, reason="renew")))
    first = pg_status(engine)
    assert opened == [RR] and first.informational_only
    assert first.highest_authorization.epoch == 1 and first.verdict.code is StatusCode.EFFECTIVE
    monkeypatch.undo()
    assert pg_status(engine).highest_authorization.epoch == 2
    assert provider_rows(engine) == before  # no in-flight marker, no restriction change
    check_history(engine)


def test_pg_a_status_read_during_a_revocation_does_not_see_it_and_the_next_call_does(engine, monkeypatch):
    seed(engine)
    ok(activate(engine, ref()))
    before = provider_rows(engine)
    opened = pinned(monkeypatch, lambda: revoke_pg(engine, rev()))
    first = pg_status(engine)
    assert opened == [RR] and first.verdict.code is StatusCode.EFFECTIVE and first.highest_revocation is None
    monkeypatch.undo()
    later = pg_status(engine)
    assert later.verdict.code is StatusCode.REVOKED and later.highest_revocation.epoch == 1
    assert provider_rows(engine) == before
    check_history(engine)


def test_pg_a_status_read_during_a_rotation_keeps_the_old_deployment_and_the_next_call_sees_the_rotation(engine,
                                                                                                        monkeypatch):
    seed(engine)
    ok(activate(engine, ref()))
    opened = pinned(monkeypatch, lambda: rotate(engine, D2))
    first = pg_status(engine, expected=D1)
    assert opened == [RR] and first.verdict.code is StatusCode.EFFECTIVE
    assert first.highest_deployment.deployment_id == D1
    monkeypatch.undo()
    later = pg_status(engine, expected=D2)
    assert later.verdict.code is StatusCode.WRONG_DEPLOYMENT and later.highest_deployment.deployment_id == D2
    check_history(engine)


def test_pg_a_status_read_during_a_restriction_change_keeps_the_old_restriction(engine, monkeypatch):
    seed(engine)
    ok(activate(engine, ref()))
    opened = pinned(monkeypatch, lambda: sql(engine, "UPDATE provider_state SET manual_block = true "
                                                     "WHERE provider = 'binance_spot'"))
    try:
        first = pg_status(engine)
        assert opened == [RR] and first.restriction is RestrictionState.CLEAR
        assert first.verdict.code is StatusCode.EFFECTIVE
        monkeypatch.undo()
        later = pg_status(engine)
        assert later.restriction is RestrictionState.MANUAL_BLOCK
        assert later.verdict.code is StatusCode.ACTIVE_RESTRICTION
    finally:  # the test's own restriction is removed here; a failure to do so propagates
        sql(engine, "UPDATE provider_state SET manual_block = false WHERE provider = 'binance_spot'")
    assert_pristine(engine)


def test_pg_a_reconciliation_during_an_activation_misses_the_new_key_and_the_next_call_finds_it(engine, monkeypatch):
    seed(engine)
    ok(activate(engine, ref()))
    opened = pinned(monkeypatch, lambda: activate(engine, ref(epoch=2, reason="late")))
    early = repository(engine).reconcile_activation(ref(epoch=2, reason="late"))
    assert opened == [RR] and (early.result.state, early.result.detail) == (Reconciled.NOT_FOUND, Detail.KEY_ABSENT)
    monkeypatch.undo()
    later = repository(engine).reconcile_activation(ref(epoch=2, reason="late"))
    assert later.result.state is Reconciled.FOUND and later.is_highest is True and later.revoked is False
    check_history(engine)


def test_pg_a_reconciliation_during_a_revocation_reports_the_snapshots_revoked_flag(engine, monkeypatch):
    seed(engine)
    ok(activate(engine, ref()))
    opened = pinned(monkeypatch, lambda: revoke_pg(engine, rev()))
    early = repository(engine).reconcile_activation(ref())
    assert opened == [RR] and early.result.state is Reconciled.FOUND and early.revoked is False
    monkeypatch.undo()
    later = repository(engine).reconcile_activation(ref())
    assert later.result.state is Reconciled.FOUND and later.revoked is True  # exactly this epoch's event
    check_history(engine)


def test_pg_a_revocation_reconciliation_during_the_revocation_misses_it_and_the_next_call_finds_it(engine,
                                                                                                  monkeypatch):
    seed(engine)
    ok(activate(engine, ref()))
    opened = pinned(monkeypatch, lambda: revoke_pg(engine, rev()))
    early = repository(engine).reconcile_revocation(rev())
    assert opened == [RR] and (early.result.state, early.result.detail) == (Reconciled.NOT_FOUND, Detail.KEY_ABSENT)
    monkeypatch.undo()
    later = repository(engine).reconcile_revocation(rev())
    assert later.result.state is Reconciled.FOUND and later.epoch_is_highest is True
    check_history(engine)


def test_pg_a_reconciliation_during_a_newer_epoch_reports_is_highest_of_its_own_snapshot(engine, monkeypatch):
    seed(engine)
    ok(activate(engine, ref()))
    opened = pinned(monkeypatch, lambda: activate(engine, ref(epoch=2, reason="renew")))
    early = repository(engine).reconcile_activation(ref())
    assert opened == [RR] and early.result.state is Reconciled.FOUND and early.is_highest is True
    monkeypatch.undo()
    later = repository(engine).reconcile_activation(ref())
    assert later.result.state is Reconciled.FOUND and later.is_highest is False  # historical FOUND stays FOUND
    check_history(engine)


def test_pg_a_reconciliation_during_a_rotation_stays_found_and_grants_nothing(engine, monkeypatch):
    seed(engine)
    ok(activate(engine, ref()))
    opened = pinned(monkeypatch, lambda: rotate(engine, D2))
    early = repository(engine).reconcile_activation(ref())
    assert opened == [RR] and early.result.state is Reconciled.FOUND
    monkeypatch.undo()
    later = repository(engine).reconcile_activation(ref())
    assert later.result.state is Reconciled.FOUND and later.is_highest is True
    assert pg_status(engine, expected=D2).verdict.code is StatusCode.WRONG_DEPLOYMENT  # found, but not current
    check_history(engine)


# ---------- lock timeouts and failure classification ----------

@pytest.mark.parametrize("cap", list(Capability))
def test_pg_a_held_provider_row_times_out_each_writer_without_any_partial_write(engine, monkeypatch, cap):
    seed_all(engine)
    ok(activate(engine, ref(cap)))
    name = STATE_OF[cap]
    sql(engine, "UPDATE provider_state SET ban_until = now() + interval '1 hour' WHERE provider = :n", n=name)
    try:
        monkeypatch.setattr(txn, "LOCK_TIMEOUT_MS", 300)
        before_rows, before_counts = provider_rows(engine), counts(engine)
        with hold(engine, name):
            with pytest.raises(LockTimeout) as first:
                activate(engine, ref(cap, epoch=2, reason="renew"))
            with pytest.raises(LockTimeout) as second:
                revoke_pg(engine, rev(cap))
        hygienic(first.value)
        hygienic(second.value)
        assert counts(engine) == before_counts and provider_rows(engine) == before_rows  # nothing partial
        assert len(event_rows(engine)) == 0
        monkeypatch.undo()
        assert ok(activate(engine, ref(cap, epoch=2, reason="renew"))).created  # a later attempt simply works
        assert ok(revoke_pg(engine, rev(cap, epoch=2))).created
    finally:  # the test's own ban is removed here; a failure to do so propagates
        sql(engine, "UPDATE provider_state SET ban_until = NULL WHERE provider = :n", n=name)
    assert_pristine(engine)
    check_history(engine)


def test_pg_a_slow_wait_is_a_statement_timeout_and_changes_nothing(engine, monkeypatch):
    seed(engine)
    ok(activate(engine, ref()))
    monkeypatch.setattr(txn, "LOCK_TIMEOUT_MS", 5000)
    monkeypatch.setattr(txn, "STATEMENT_TIMEOUT_MS", 300)  # fires before the lock timeout
    before = counts(engine)
    with hold(engine, SPOT):
        with pytest.raises(StatementTimeout) as first:
            activate(engine, ref(epoch=2, reason="renew"))
        with pytest.raises(StatementTimeout) as second:
            revoke_pg(engine, rev())
    hygienic(first.value)
    hygienic(second.value)
    assert counts(engine) == before
    check_history(engine)


def test_pg_an_unreachable_database_fails_closed_for_every_operation_with_secret_free_text(postgres_db):
    bad = create_engine(make_url(postgres_db).set(port=1), connect_args={"connect_timeout": 2})
    try:
        for call in (lambda: activate(bad, ref()), lambda: revoke_pg(bad, rev()), lambda: pg_status(bad)):
            with pytest.raises(DatabaseUnavailable) as caught:
                call()
            hygienic(caught.value)
    finally:
        bad.dispose()


def test_pg_an_unexpected_programming_error_propagates_unchanged_and_writes_nothing(engine, monkeypatch):
    seed(engine)
    ok(activate(engine, ref()))
    before = counts(engine)

    def broken(*_args, **_kwargs):
        raise RuntimeError("a bug, not a database failure")
    monkeypatch.setattr(repo, "_lock_provider_row", broken)
    with pytest.raises(RuntimeError):
        activate(engine, ref(epoch=2, reason="renew"))
    with pytest.raises(RuntimeError):
        revoke_pg(engine, rev())
    monkeypatch.undo()
    assert counts(engine) == before
    check_history(engine)


# ---------- the read methods write nothing, even while another actor writes ----------

def test_pg_status_and_reconciliation_issue_no_write_and_take_no_lock_while_a_writer_commits(engine, postgres_db,
                                                                                             monkeypatch):
    seed(engine)
    ok(activate(engine, ref()))
    base = counts(engine)
    reader_engine, statements = create_engine(postgres_db), []

    def record(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)
    writes = []
    try:
        event.listen(reader_engine, "before_cursor_execute", record)  # only the reader's own connections
        def writer() -> None:
            if not writes:  # one legitimate write by ANOTHER actor, on another engine
                writes.append(ok(revoke_pg(engine, rev())))
        opened = pinned(monkeypatch, writer)
        reader = NetworkAuthorizationRepository(reader_engine)
        status = reader.read_authorization_status(CAP, DeploymentIdentity(D1), policy(CAP))
        reconciled = reader.reconcile_activation(ref())
        monkeypatch.undo()
    finally:
        event.remove(reader_engine, "before_cursor_execute", record)
        reader_engine.dispose()
    assert opened == [RR, RR]  # both reads ran read-only at REPEATABLE READ
    assert status.informational_only and status.verdict.code is StatusCode.EFFECTIVE  # the writer's commit is unseen
    assert reconciled.result.state is Reconciled.FOUND
    issued = " ".join(statements).upper()
    assert statements and not re.search(r"\b(INSERT|UPDATE|DELETE)\b|\bFOR (NO KEY )?(UPDATE|SHARE)\b", issued), issued
    after = counts(engine)  # the only change is the writer's own: one event and one audit row
    assert after["audit_log"] == base["audit_log"] + 1 and len(event_rows(engine)) == 1
    assert after["network_authorization"] == base["network_authorization"]
    assert_pristine(engine)  # no in-flight marker, no restriction change
    check_history(engine)


# ---------- a bounded mixed workload ----------

def test_pg_a_bounded_mixed_workload_keeps_the_history_consistent_and_reports_deadlocks(engine, patient,
                                                                                        record_property):
    seed(engine)
    ok(activate(engine, ref()))
    (fresh,) = rotation_ids(1, (D1,))
    assert len({D1, D2, fresh}) == 3  # the rotation target collides with no existing identity
    before_rows, before_deadlocks = provider_rows(engine), deadlocks(engine)
    results = run_together(
        lambda: activate(engine, ref(epoch=2, reason="renew")),
        lambda: activate(engine, ref(epoch=2, reason="renew")),
        lambda: revoke_pg(engine, rev()),
        lambda: revoke_pg(engine, rev()),
        lambda: rotate(engine, fresh),
        lambda: pg_status(engine),
        lambda: pg_status(engine),
        lambda: repository(engine).reconcile_activation(ref()),
        lambda: repository(engine).reconcile_revocation(rev()))
    outcomes = [type(r).__name__ for r in results]
    first, second, revoke_a, revoke_b, rotated, status_a, status_b, rec_act, rec_rev = results
    # What each outcome may be follows from the preconditions, not from what happened to pass:
    # - Epoch 1 exists before the workload starts, so a revocation of it is always valid (never MissingAuthorization):
    #   exactly one of the two identical revocations creates the event, the other identifies it.
    # - The two activations are identical (same natural key and fields), so the later one is an idempotent repeat. The
    #   only legitimate refusal is WrongDeployment, when the rotation committed before the activation attempt.
    # - The rotation targets a fresh identity and always succeeds. Status and reconciliation always describe SOME
    #   consistent snapshot: they never raise, and never report corruption or an unavailable clock.
    # A deadlock would surface as DatabaseUnavailable and a slow runner as LockTimeout: both fail here, never accepted.
    must_succeed = (revoke_a, revoke_b, rotated, status_a, status_b, rec_act, rec_rev)
    assert all(not isinstance(r, Exception) for r in must_succeed), outcomes
    for r in (first, second):
        assert not isinstance(r, Exception) or isinstance(r, WrongDeployment), outcomes
    assert sorted([revoke_a.created, revoke_b.created]) == [False, True]
    succeeded = [r for r in (first, second) if not isinstance(r, Exception)]
    assert sum(r.created for r in succeeded) == (1 if succeeded else 0)  # never two epochs from identical commands
    assert [r[1] for r in auth_rows(engine)] == ([1, 2] if succeeded else [1])
    for got in (status_a, status_b):  # an older or newer snapshot is fine; a corrupt or timeless one is not
        assert got.verdict.code in {StatusCode.EFFECTIVE, StatusCode.REVOKED, StatusCode.WRONG_DEPLOYMENT}, outcomes
    assert rec_act.result.state is Reconciled.FOUND  # epoch 1 existed before the workload began
    assert rec_rev.result.state in {Reconciled.FOUND, Reconciled.NOT_FOUND}  # before or after the revocation committed
    assert rec_rev.result.detail in {Detail.MATCH, Detail.KEY_ABSENT}, outcomes
    after_deadlocks = deadlocks(engine)
    record_property("outcomes", ",".join(outcomes))
    print(f"mixed workload: outcomes={outcomes} deadlocks_before={before_deadlocks} after={after_deadlocks}")
    # the database-wide, possibly lagging counter is diagnostic only: the assertions above are the evidence
    assert provider_rows(engine) == before_rows
    check_history(engine)
