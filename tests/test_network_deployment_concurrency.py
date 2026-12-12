"""PostgreSQL concurrency and failure verification of deployment provisioning and rotation (M2-C8e-3d).

Test-only. Every PostgreSQL test uses the guarded disposable database (skipped locally without TEST_POSTGRES_URL, run in
CI). Nothing here can wait without a bound: every lock wait is limited by lock_timeout, every thread result by a finite
timeout, every polling loop by a deadline. Finite tests are evidence, never a proof of deadlock freedom."""
import threading
import time
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager

import pytest
from sqlalchemy import Connection, create_engine, event, text
from sqlalchemy.engine import Engine, make_url
from sqlalchemy.exc import DBAPIError, OperationalError

from tests.test_network_deployment_repository import D1, D2, D3, NOT_PRISTINE, Driver, prov, rot
from tradeplat.market_data import _network_repository_txn as txn
from tradeplat.market_data import network_authorization_contract as contract
from tradeplat.market_data.network_authorization_contract import (
    DatabaseUnavailable,
    Detail,
    InternalSchemaMismatch,
    LockTimeout,
    OperationConflict,
    Reconciled,
    StatementTimeout,
    UnknownCommitOutcome,
    confirmation_phrase,
)
from tradeplat.market_data.network_deployment_repository import LOCK_ORDER, NetworkDeploymentRepository

RESULT_TIMEOUT_S = 40  # no thread result is ever awaited without a bound
SPOT, WS, GECKO = LOCK_ORDER


def uuid_n(i: int) -> str:
    return f"123e4567-e89b-42d3-a456-4266141740{i:02d}"


def rotation_ids(count: int, provisioned: tuple[str, ...]) -> list[str]:
    """Fresh identities for a rotation workload. uuid_n(1..3) equal D1..D3, so the range starts at 11. A rotation
    onto an already used identity is (correctly) refused, so a colliding fixture would fail for the wrong reason."""
    ids = [uuid_n(i + 10) for i in range(1, count + 1)]
    assert len(set(ids)) == count and not set(ids) & {D1, D2, D3, *provisioned}
    for identity in ids:
        rot(identity)  # the contract's own UUID validation
    return ids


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


def sql(engine: Engine, statement: str, **params: object) -> list[tuple[object, ...]]:
    with engine.begin() as c:
        result = c.execute(text(statement), params)
        return [tuple(r) for r in result.all()] if result.returns_rows else []


def count(engine: Engine, table: str) -> int:
    value = sql(engine, f"SELECT count(*) FROM {table}")[0][0]  # noqa: S608  (fixed table names)
    assert isinstance(value, int)
    return value


def generations(engine: Engine) -> list[int]:
    return [int(str(r[0])) for r in sql(engine, "SELECT generation FROM network_deployment ORDER BY generation")]


def audited(engine: Engine) -> list[int]:
    rows = sql(engine, "SELECT detail FROM audit_log WHERE action LIKE 'network_deployment_%' ORDER BY id")
    return sorted(int(r[0]["generation"]) for r in rows)  # type: ignore[index]


def provider_rows(engine: Engine) -> list[tuple[object, ...]]:
    return sql(engine, "SELECT * FROM provider_state ORDER BY provider")


def sqlstate(exc: DBAPIError) -> str | None:
    state = getattr(exc.orig, "sqlstate", None)
    return state if isinstance(state, str) else None


def capture(call: Callable[[], object]) -> object:
    """The result or the exception of a call, so a thread never loses an outcome."""
    try:
        return call()
    except Exception as exc:  # noqa: BLE001  (the test inspects the exact type)
        return exc


def run_together(*calls: Callable[[], object]) -> list[object]:
    barrier = threading.Barrier(len(calls))

    def go(call: Callable[[], object]) -> object:
        barrier.wait(timeout=15)
        return capture(call)
    with ThreadPoolExecutor(len(calls)) as pool:
        return [f.result(timeout=RESULT_TIMEOUT_S) for f in [pool.submit(go, c) for c in calls]]


def do_provision(engine: Engine, ref: contract.DeploymentRef) -> Callable[[], object]:
    return lambda: NetworkDeploymentRepository(engine).provision_deployment(ref, confirmation_phrase(ref))


def do_rotate(engine: Engine, ref: contract.DeploymentRef) -> Callable[[], object]:
    return lambda: NetworkDeploymentRepository(engine).rotate_deployment(ref, confirmation_phrase(ref))


def wait_until(predicate: Callable[[], bool], timeout_s: float = 12.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return False


@contextmanager
def hold(engine: Engine, *names: str) -> Iterator[Connection]:
    """Another connection that holds FOR UPDATE on the named provider_state rows until the block ends."""
    conn = engine.connect()
    try:
        for name in names:
            conn.execute(text("SELECT provider FROM provider_state WHERE provider = :n FOR UPDATE"), {"n": name})
        yield conn
    finally:
        conn.rollback()
        conn.close()


def is_locked(engine: Engine, name: str) -> bool:
    """True when somebody else holds the row (NOWAIT refuses at once with 55P03)."""
    conn = engine.connect()
    try:
        conn.execute(text("SELECT provider FROM provider_state WHERE provider = :n FOR UPDATE NOWAIT"), {"n": name})
        return False
    except DBAPIError as exc:
        return sqlstate(exc) == "55P03"
    finally:
        conn.rollback()
        conn.close()


def waiting_pids(engine: Engine) -> list[int]:
    rows = sql(engine, "SELECT pid FROM pg_stat_activity WHERE datname = current_database() "
                       "AND wait_event_type = 'Lock' AND pid <> pg_backend_pid()")
    return [int(str(r[0])) for r in rows]


def deadlocks(engine: Engine) -> int:
    # database-wide and updated asynchronously by PostgreSQL: it may lag, and it can include unrelated activity
    value = sql(engine, "SELECT deadlocks FROM pg_stat_database WHERE datname = current_database()")[0][0]
    assert isinstance(value, int)
    return value


def check_history(engine: Engine, successes: int) -> None:
    """The invariants that must hold after any workload: consecutive generations and one audit row per generation."""
    gens = generations(engine)
    assert gens == list(range(1, len(gens) + 1)) and len(gens) == successes
    assert audited(engine) == gens and count(engine, "audit_log") == len(gens)
    stamps = sql(engine, "SELECT d.created_at = a.at FROM network_deployment d JOIN audit_log a "
                         "ON (a.detail ->> 'generation')::int = d.generation")
    assert len(stamps) == len(gens) and all(r[0] is True for r in stamps)


# ---------- offline: public messages never carry anything sensitive ----------

def test_every_fixed_error_message_is_free_of_sql_urls_credentials_and_paths():
    base = contract.AuthorizationOperationError
    names = [n for n, v in vars(contract).items() if isinstance(v, type) and issubclass(v, base) and v is not base]
    assert len(names) >= 18
    for name in names:
        error = getattr(contract, name)()
        shown = (str(error) + repr(error)).lower()
        for needle in ("select", "insert", "update", "delete", "postgresql+", "password", "://", "/", "\\",
                       "provider_state", "network_deployment", "secret", "token"):
            assert needle not in shown, (name, needle)


# ---------- 4. lock order ----------

def test_pg_the_first_two_locks_are_held_while_the_third_blocks_and_nothing_is_inserted(engine, monkeypatch):
    monkeypatch.setattr(txn, "LOCK_TIMEOUT_MS", 4000)
    ref = prov()
    with hold(engine, GECKO), ThreadPoolExecutor(1) as pool:
        future = pool.submit(capture, do_provision(engine, ref))
        # it took binance_spot and binance_ws_notify first and is now waiting for the third, in that order
        assert wait_until(lambda: is_locked(engine, SPOT) and is_locked(engine, WS))
        assert count(engine, "network_deployment") == 0 and count(engine, "audit_log") == 0  # nothing while blocked
        result = future.result(timeout=RESULT_TIMEOUT_S)
    assert isinstance(result, LockTimeout)
    assert count(engine, "network_deployment") == 0 and count(engine, "audit_log") == 0
    assert not is_locked(engine, SPOT) and not is_locked(engine, WS)  # the refusal released everything
    assert capture(do_provision(engine, ref)).created  # type: ignore[attr-defined]  # and it works afterwards


# ---------- 5. concurrent provisioning ----------

def test_pg_concurrent_identical_provisions_create_one_row_and_one_audit_entry(engine):
    first, second = run_together(do_provision(engine, prov()), do_provision(engine, prov()))
    assert sorted(r.created for r in (first, second)) == [False, True]  # type: ignore[attr-defined]
    assert first.deployment == second.deployment  # type: ignore[attr-defined]
    check_history(engine, 1)


def test_pg_concurrent_provisions_of_different_identities_allow_exactly_one(engine):
    results = run_together(do_provision(engine, prov(D1)), do_provision(engine, prov(D2)))
    wins = [r for r in results if not isinstance(r, Exception)]
    refused = [r for r in results if isinstance(r, Exception)]
    assert len(wins) == 1 and len(refused) == 1 and isinstance(refused[0], OperationConflict)
    check_history(engine, 1)
    assert sql(engine, "SELECT deployment_id FROM network_deployment") == [(wins[0].deployment.deployment_id,)]


def test_pg_concurrent_provisions_with_conflicting_intent_never_overwrite(engine):
    results = run_together(do_provision(engine, prov(reason="one")), do_provision(engine, prov(reason="two")))
    wins = [r for r in results if not isinstance(r, Exception)]
    assert len(wins) == 1 and any(isinstance(r, OperationConflict) for r in results)
    check_history(engine, 1)
    assert sql(engine, "SELECT reason FROM network_deployment") == [(wins[0].deployment.reason,)]


# ---------- 6. concurrent rotation ----------

def test_pg_concurrent_rotations_allocate_distinct_consecutive_generations(engine):
    do_provision(engine, prov())()
    results = run_together(do_rotate(engine, rot(D2)), do_rotate(engine, rot(D3, reason="other")))
    wins = [r for r in results if not isinstance(r, Exception)]
    assert wins and all(isinstance(r, LockTimeout) for r in results if isinstance(r, Exception))  # a safe refusal only
    assert sorted(w.deployment.generation for w in wins) == list(range(2, 2 + len(wins)))  # distinct, no gap
    check_history(engine, 1 + len(wins))
    top = max(w.deployment.generation for w in wins)
    assert sum(w.is_highest for w in wins) >= 1 and generations(engine)[-1] == top


def test_pg_concurrent_identical_rotations_apply_once(engine):
    do_provision(engine, prov())()
    results = run_together(do_rotate(engine, rot(D2)), do_rotate(engine, rot(D2)))
    wins = [r for r in results if not isinstance(r, Exception)]
    assert wins and all(isinstance(r, LockTimeout) for r in results if isinstance(r, Exception))
    assert sum(w.created for w in wins) == 1  # the other one is a repeat of committed state
    check_history(engine, 2)


def test_pg_a_stale_expected_generation_refuses_under_concurrency(engine):
    do_provision(engine, prov())()
    results = run_together(do_rotate(engine, rot(D2, gen=2)), do_rotate(engine, rot(D3, reason="x", gen=2)))
    wins = [r for r in results if not isinstance(r, Exception)]
    assert len(wins) == 1 and wins[0].deployment.generation == 2
    assert all(isinstance(r, (OperationConflict, LockTimeout)) for r in results if isinstance(r, Exception))
    check_history(engine, 2)


def test_pg_a_historical_rotation_is_never_applied_again_and_is_not_highest(engine):
    do_provision(engine, prov())()
    do_rotate(engine, rot(D2))()
    do_rotate(engine, rot(D3, reason="later"))()
    again = do_rotate(engine, rot(D2))()
    assert not again.created and not again.is_highest  # type: ignore[attr-defined]
    check_history(engine, 3)
    rec = NetworkDeploymentRepository(engine).reconcile_deployment_operation(rot(D2))
    assert rec.result.state is Reconciled.FOUND and rec.is_highest is False


# ---------- 7. rotation versus single-row holders ----------

@pytest.mark.parametrize("name", LOCK_ORDER)
def test_pg_rotation_waits_for_a_single_row_holder_and_refuses_when_it_is_held_too_long(engine, monkeypatch, name):
    do_provision(engine, prov())()
    before = provider_rows(engine)
    monkeypatch.setattr(txn, "LOCK_TIMEOUT_MS", 400)
    with hold(engine, name):
        refused = capture(do_rotate(engine, rot(D2)))  # held past the timeout: a safe refusal
    assert isinstance(refused, LockTimeout)
    assert generations(engine) == [1] and audited(engine) == [1]
    monkeypatch.setattr(txn, "LOCK_TIMEOUT_MS", 15000)
    with hold(engine, name) as holder, ThreadPoolExecutor(1) as pool:  # held briefly: the rotation just waits
        future = pool.submit(capture, do_rotate(engine, rot(D2)))
        assert wait_until(lambda: len(waiting_pids(engine)) >= 1)
        assert generations(engine) == [1]  # still blocked, nothing inserted
        holder.rollback()  # the holder finishes without ever needing another capability row
        done = future.result(timeout=RESULT_TIMEOUT_S)
    assert not isinstance(done, Exception) and done.deployment.generation == 2  # type: ignore[attr-defined]
    check_history(engine, 2)
    assert provider_rows(engine) == before  # no restriction, marker or strike touched


# ---------- 8. mixed workload and deadlock evidence ----------

def test_pg_a_bounded_mixed_workload_keeps_the_history_consistent_and_reports_deadlocks(engine, monkeypatch):
    do_provision(engine, prov())()
    monkeypatch.setattr(txn, "LOCK_TIMEOUT_MS", 3000)
    before_rows, before_deadlocks = provider_rows(engine), deadlocks(engine)

    def holder(index: int) -> Callable[[], object]:
        name = LOCK_ORDER[index % 3]

        def go() -> object:
            with engine.connect() as conn:
                conn.execute(text("SELECT provider FROM provider_state WHERE provider = :n FOR UPDATE"), {"n": name})
                conn.execute(text("SELECT pg_sleep(0.05)"))  # the single-row holder never needs a second row
                conn.rollback()
            return "held"
        return go

    calls: list[Callable[[], object]] = []
    for i, identity in enumerate(rotation_ids(6, (prov().deployment_id,)), start=1):
        calls.append(do_rotate(engine, rot(identity, reason=f"r{i}")))
        calls.append(holder(i))
    results = run_together(*calls)
    rotations = results[0::2]
    wins = [r for r in rotations if not isinstance(r, Exception)]
    timeouts = [r for r in rotations if isinstance(r, LockTimeout)]
    other = [r for r in rotations if isinstance(r, Exception) and not isinstance(r, LockTimeout)]
    assert other == [] and all(r == "held" for r in results[1::2])  # only successes or safe lock-timeout refusals
    check_history(engine, 1 + len(wins))
    after_deadlocks = deadlocks(engine)
    print(f"mixed workload: successes={len(wins)} lock_timeouts={len(timeouts)} generations={generations(engine)} "
          f"audit_rows={count(engine, 'audit_log')} deadlocks_before={before_deadlocks} after={after_deadlocks}")
    # the database-wide, possibly lagging counter is diagnostic only: the assertions above are the evidence
    assert provider_rows(engine) == before_rows


def test_pg_a_real_deadlock_is_a_safe_refusal_with_nothing_changed(engine, monkeypatch):
    """Reproduce a deadlock between the repository's lock order and a hostile connection that locks in the REVERSE order
    (the situation the fixed order exists to prevent). PostgreSQL must abort exactly one side; the repository side maps
    to LockTimeout and writes nothing."""
    do_provision(engine, prov())()
    monkeypatch.setattr(txn, "LOCK_TIMEOUT_MS", 6000)
    hostile_error: list[object] = []
    stop = threading.Event()  # set on any exit so the hostile connection can never outlive the test

    def hostile() -> None:
        conn = engine.connect()
        try:
            conn.execute(text("SET LOCAL lock_timeout = '6s'"))
            conn.execute(text("SELECT provider FROM provider_state WHERE provider = :n FOR UPDATE"), {"n": GECKO})
            # the repository now holds binance_spot and waits for GECKO
            if not wait_until(lambda: stop.is_set() or is_locked(engine, SPOT)) or stop.is_set():
                return
            conn.execute(text("SELECT provider FROM provider_state WHERE provider = :n FOR UPDATE"), {"n": SPOT})
        except DBAPIError as exc:
            hostile_error.append(sqlstate(exc))
        except Exception as exc:  # noqa: BLE001  (a surprise must fail the test, not vanish in the thread)
            hostile_error.append(f"UNEXPECTED {type(exc).__name__}")
        finally:
            conn.rollback()
            conn.close()

    thread = threading.Thread(target=hostile, daemon=True)
    thread.start()
    try:
        assert wait_until(lambda: is_locked(engine, GECKO))
        result = capture(do_rotate(engine, rot(D2)))
    finally:
        stop.set()
        thread.join(timeout=RESULT_TIMEOUT_S)
    assert not thread.is_alive()
    assert not any(str(e).startswith("UNEXPECTED") for e in hostile_error), hostile_error
    # either side may be chosen as the victim; exactly one of them was refused, safely
    repository_refused = isinstance(result, LockTimeout)
    hostile_refused = bool(hostile_error)
    assert repository_refused or hostile_refused
    if repository_refused:
        assert generations(engine) == [1] and audited(engine) == [1]
    else:
        assert not isinstance(result, Exception) and generations(engine) == [1, 2]
        assert hostile_error == ["40P01"] or hostile_error == ["55P03"]
    check_history(engine, len(generations(engine)))


# ---------- 9. audit atomicity ----------

def test_pg_a_hidden_audit_table_rolls_a_rotation_back_and_leaves_no_audit_entry(engine):
    do_provision(engine, prov())()
    sql(engine, "ALTER TABLE audit_log RENAME TO audit_log_hidden")
    try:
        with pytest.raises(InternalSchemaMismatch):
            NetworkDeploymentRepository(engine).rotate_deployment(rot(D2), confirmation_phrase(rot(D2)))
    finally:
        sql(engine, "ALTER TABLE audit_log_hidden RENAME TO audit_log")
    assert generations(engine) == [1] and audited(engine) == [1]  # no row and no audit entry for generation 2
    check_history(engine, 1)


def test_pg_repeats_and_conflicts_write_no_audit_entry(engine):
    do_provision(engine, prov())()
    do_rotate(engine, rot(D2))()
    for call in (do_provision(engine, prov()), do_rotate(engine, rot(D2))):
        assert not call().created  # type: ignore[attr-defined]
    for call in (do_provision(engine, prov(D3)), do_rotate(engine, rot(D2, reason="other")),
                 do_rotate(engine, rot(D3, gen=9))):
        assert isinstance(capture(call), OperationConflict)
    check_history(engine, 2)


# ---------- 10. unknown commit ----------

def test_pg_a_commit_that_fails_before_persisting_is_unknown_not_retried_and_reconciles_as_not_found(engine):
    do_provision(engine, prov())()
    ref, attempts = rot(D2), []

    def boom(conn):
        attempts.append(1)
        raise OperationalError("COMMIT", {}, Driver(None, "connection lost"))
    event.listen(engine, "commit", boom)
    try:
        with pytest.raises(UnknownCommitOutcome) as caught:
            NetworkDeploymentRepository(engine).rotate_deployment(ref, confirmation_phrase(ref))
    finally:
        event.remove(engine, "commit", boom)
    assert caught.value.ref is ref and attempts == [1]  # carries the reference, exactly one attempt
    assert generations(engine) == [1]
    repository = NetworkDeploymentRepository(engine)
    assert repository.reconcile_deployment_operation(ref).result.state is Reconciled.NOT_FOUND


def test_pg_a_commit_whose_acknowledgement_is_lost_reconciles_as_found_but_a_conflict_never_does(engine, monkeypatch):
    do_provision(engine, prov())()
    ref, attempts = rot(D2), []
    real = engine.dialect.do_commit

    def lost(dbapi_connection):
        attempts.append(1)
        real(dbapi_connection)
        raise OperationalError("COMMIT", {}, Driver(None, "acknowledgement lost"))
    monkeypatch.setattr(engine.dialect, "do_commit", lost)
    with pytest.raises(UnknownCommitOutcome) as caught:
        NetworkDeploymentRepository(engine).rotate_deployment(ref, confirmation_phrase(ref))
    monkeypatch.undo()
    assert caught.value.ref is ref and attempts == [1]
    repository = NetworkDeploymentRepository(engine)
    assert repository.reconcile_deployment_operation(ref).result.state is Reconciled.FOUND
    conflicting = repository.reconcile_deployment_operation(rot(D2, reason="different"))
    assert conflicting.result.detail is Detail.KEY_CONFLICT and conflicting.result.state is not Reconciled.FOUND
    check_history(engine, 2)


def test_pg_a_connection_killed_while_waiting_for_a_lock_is_unavailable_and_changes_nothing(engine, monkeypatch):
    do_provision(engine, prov())()
    monkeypatch.setattr(txn, "LOCK_TIMEOUT_MS", 15000)
    ref = rot(D2)
    with hold(engine, GECKO), ThreadPoolExecutor(1) as pool:
        future = pool.submit(capture, do_rotate(engine, ref))
        assert wait_until(lambda: len(waiting_pids(engine)) >= 1)
        for pid in waiting_pids(engine):
            sql(engine, "SELECT pg_terminate_backend(:p)", p=pid)
        result = future.result(timeout=RESULT_TIMEOUT_S)
    assert isinstance(result, DatabaseUnavailable)  # killed before any COMMIT was requested: nothing was written
    assert generations(engine) == [1]
    assert NetworkDeploymentRepository(engine).reconcile_deployment_operation(ref).result.state is Reconciled.NOT_FOUND


def test_pg_an_unreachable_database_is_indeterminate_for_reconciliation(postgres_db):
    bad = create_engine(make_url(postgres_db).set(port=1), connect_args={"connect_timeout": 2})
    try:
        got = NetworkDeploymentRepository(bad).reconcile_deployment_operation(rot(D2))
        assert (got.result.state, got.result.detail, got.is_highest) == (Reconciled.INDETERMINATE,
                                                                         Detail.UNAVAILABLE, None)
    finally:
        bad.dispose()


# ---------- 11. provider-state safety ----------

def test_pg_provisioning_and_rotation_leave_every_provider_row_unchanged(engine):
    before = provider_rows(engine)
    assert len(before) == 3 and sql(engine, f"SELECT provider FROM provider_state WHERE {NOT_PRISTINE}") == []  # noqa: S608
    do_provision(engine, prov())()
    do_rotate(engine, rot(D2))()
    do_rotate(engine, rot(D3, reason="again"))()
    assert provider_rows(engine) == before
    assert sql(engine, "SELECT count(*) FROM network_authorization") == [(0,)]


# ---------- 12. snapshot consistency ----------

def test_pg_reads_see_only_committed_state_and_never_block_on_a_pending_rotation(engine):
    do_provision(engine, prov())()
    repository = NetworkDeploymentRepository(engine)
    pending = engine.connect()
    try:
        pending.execute(text("INSERT INTO network_deployment (generation, deployment_id, provisioned_by, reason, "
                             "created_at) VALUES (2, :d, 'alice', 'next', clock_timestamp())"), {"d": D2})
        status = repository.read_deployment_status()  # not blocked, and the uncommitted generation is invisible
        assert (status.count, status.highest.generation) == (1, 1)  # type: ignore[union-attr]
        assert repository.reconcile_deployment_operation(rot(D2)).result.state is Reconciled.NOT_FOUND
        assert repository.reconcile_deployment_operation(prov()).is_highest is True
        pending.commit()
    finally:
        pending.close()
    status = repository.read_deployment_status()
    assert (status.count, status.highest.generation) == (2, 2)  # type: ignore[union-attr]
    now = repository.reconcile_deployment_operation(prov())
    assert now.result.state is Reconciled.FOUND and now.is_highest is False
    assert repository.reconcile_deployment_operation(rot(D2)).is_highest is True


def test_pg_every_read_is_internally_consistent_while_rotations_commit(engine):
    do_provision(engine, prov())()
    repository = NetworkDeploymentRepository(engine)
    done = threading.Event()
    outcomes: list[object] = []

    identities = rotation_ids(8, (prov().deployment_id,))

    def writer() -> None:
        try:
            for i, identity in enumerate(identities, start=1):
                outcomes.append(capture(do_rotate(engine, rot(identity, reason=f"r{i}"))))
        finally:
            done.set()

    thread = threading.Thread(target=writer, daemon=True)
    thread.start()
    reads, deadline = 0, time.monotonic() + RESULT_TIMEOUT_S
    while (not done.is_set() or reads < 5) and time.monotonic() < deadline:
        status = repository.read_deployment_status()
        assert status.highest is not None and status.count == status.highest.generation  # one snapshot: no mixing
        rec = repository.reconcile_deployment_operation(prov())
        assert rec.result.state is Reconciled.FOUND and rec.is_highest in (True, False)
        reads += 1
    thread.join(timeout=RESULT_TIMEOUT_S)
    assert done.is_set() and all(not isinstance(o, Exception) for o in outcomes) and reads >= 5
    check_history(engine, 9)
    final = repository.read_deployment_status()
    assert final.count == 9 and repository.reconcile_deployment_operation(prov()).is_highest is False


# ---------- 13. failure classification (real SQLSTATEs, fixed messages) ----------

def hygienic(error: Exception) -> None:
    shown = (str(error) + repr(error)).lower()
    for needle in ("select", "insert", "network_deployment", "provider_state", "postgresql+", "password", "://", "/",
                   "\\", "violates", "detail"):
        assert needle not in shown, needle


def test_pg_real_failures_become_fixed_secret_free_errors(engine, monkeypatch):
    do_provision(engine, prov())()
    seen: list[Exception] = []

    monkeypatch.setattr(txn, "LOCK_TIMEOUT_MS", 300)
    with hold(engine, GECKO):
        with pytest.raises(LockTimeout) as e1, txn.short_txn(engine) as s:
            s.execute(text("SELECT provider FROM provider_state WHERE provider = :n FOR UPDATE"), {"n": GECKO})
        seen.append(e1.value)
    monkeypatch.undo()

    monkeypatch.setattr(txn, "STATEMENT_TIMEOUT_MS", 50)
    with pytest.raises(StatementTimeout) as e2, txn.short_txn(engine) as s:
        s.execute(text("SELECT pg_sleep(3)"))
    seen.append(e2.value)
    monkeypatch.undo()

    insert = ("INSERT INTO network_deployment (generation, deployment_id, provisioned_by, reason, created_at) "
              "VALUES (:g, :d, 'x', 'y', now())")
    with pytest.raises(OperationConflict) as e3, txn.short_txn(engine) as s:  # 23505: generation 1 already exists
        s.execute(text(insert), {"g": 1, "d": D3})
    seen.append(e3.value)
    with pytest.raises(InternalSchemaMismatch) as e4, txn.short_txn(engine) as s:  # 23514: generation_positive
        s.execute(text(insert), {"g": 0, "d": D3})
    seen.append(e4.value)

    bad = create_engine(make_url(str(engine.url)).set(port=1), connect_args={"connect_timeout": 2})
    try:
        with pytest.raises(DatabaseUnavailable) as e5, txn.short_txn(bad) as s:
            s.execute(text("SELECT 1"))
        seen.append(e5.value)
    finally:
        bad.dispose()
    for error in seen:
        hygienic(error)
    assert len({type(e) for e in seen}) == 5
    check_history(engine, 1)


def test_pg_the_transaction_helper_never_retries(engine):
    attempts: list[int] = []

    def boom(conn):
        attempts.append(1)
        raise OperationalError("COMMIT", {}, Driver(None, "connection lost"))
    event.listen(engine, "commit", boom)
    try:
        with pytest.raises(UnknownCommitOutcome), txn.short_txn(engine) as s:
            s.execute(text("SELECT 1"))
    finally:
        event.remove(engine, "commit", boom)
    assert attempts == [1]


def test_the_rotation_fixture_identities_are_disjoint_from_the_provisioned_ones():
    ids = rotation_ids(8, (prov().deployment_id,))
    assert uuid_n(1) == D1 and D1 not in ids  # the collision that made two tests fail in CI #52
    assert len(ids) == len(set(ids)) == 8 and not {D1, D2, D3} & set(ids)
    with pytest.raises(AssertionError):
        rotation_ids(1, (uuid_n(11),))  # the guard itself rejects an overlap
