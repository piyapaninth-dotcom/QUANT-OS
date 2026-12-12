"""Policy registration repository (M2-C8e-3b). Part 1 is offline (fakes, no connection). Part 2 needs real
PostgreSQL and is skipped locally without TEST_POSTGRES_URL (it runs in CI against the disposable database)."""
import inspect
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, event, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError, IntegrityError, OperationalError, ProgrammingError

from tests.test_network_authorization_contract import CAP, policy
from tradeplat.market_data import _network_repository_txn as txn
from tradeplat.market_data import network_capabilities as nc
from tradeplat.market_data import network_policy_repository as repo
from tradeplat.market_data import provider_gate
from tradeplat.market_data.network_authorization_contract import (
    CorruptHistory,
    DatabaseUnavailable,
    Detail,
    InternalSchemaMismatch,
    LockTimeout,
    OperationConflict,
    PolicyRegisterRef,
    Reconciled,
    ReconciliationResult,
    StatementTimeout,
    UnknownCommitOutcome,
    UnsupportedBackend,
    snapshot_of,
)
from tradeplat.market_data.network_policy_repository import NetworkPolicyRepository

SOURCE = Path(repo.__file__)
NOW = datetime(2030, 1, 1, 12, 0, 0, 123456, tzinfo=UTC)


def ref(**over: object) -> PolicyRegisterRef:
    return PolicyRegisterRef.of(nc.policy_to_canonical(policy(**over)))


def fake_pg_engine():
    """A PostgreSQL-dialect engine that is never connected to (create_engine is lazy)."""
    return create_engine("postgresql+psycopg://u:p@127.0.0.1:1/ci")


def row_of(r: PolicyRegisterRef, **over: object):
    s = snapshot_of(r)
    base: dict[str, object] = dict(policy_hash=s.policy_hash, capability=s.capability,
                                   canonical_policy=s.canonical_policy, max_lifetime_s=s.max_lifetime_s, created_at=NOW)
    base.update(over)
    return SimpleNamespace(**base)


class FakeResult:
    def __init__(self, value):
        self.value = value

    def first(self):
        return self.value

    def scalar_one(self):
        return self.value


class FakeSession:
    """Answers only what the repository asks: the clock, the INSERT ... ON CONFLICT, the read-back, and add()."""
    def __init__(self, row=None, conflict=False):
        self.row, self.conflict, self.added = row, conflict, []

    def execute(self, stmt, *args, **kwargs):
        if stmt.__class__.__name__ == "Insert":
            return FakeResult(None if self.conflict else ("h",))
        return FakeResult(NOW)  # the clock

    def scalar(self, stmt):
        return self.row

    def add(self, obj):
        self.added.append(obj)


def fake_txn(session):
    def txn(engine, *, read_only=False):
        @contextmanager
        def cm():
            yield session
        return cm()
    return txn


def use(monkeypatch, session):
    monkeypatch.setattr(repo, "_txn", fake_txn(session))
    return NetworkPolicyRepository(fake_pg_engine())


# ---------- construction and validation (no database access) ----------

def test_only_postgresql_engines_are_accepted():
    for bad in (create_engine("sqlite://"), None, "postgresql://x", object()):
        with pytest.raises(UnsupportedBackend):
            NetworkPolicyRepository(bad)  # type: ignore[arg-type]
    assert NetworkPolicyRepository(fake_pg_engine())


def test_invalid_input_is_refused_before_any_database_access(monkeypatch):
    def forbidden(*a, **k):
        raise AssertionError("the database was touched")
    monkeypatch.setattr(repo, "_txn", forbidden)
    r = NetworkPolicyRepository(fake_pg_engine())
    good = ref()
    for operator, reason in (("", "ok"), ("  ", "ok"), ("a" * 65, "ok"), ("alice", ""), ("alice", "r" * 501),
                             (None, "ok"), ("alice", None), ("a\nb", "ok")):
        with pytest.raises(nc.ContractError):
            r.register_policy(good, operator, reason)  # type: ignore[arg-type]
    for bad_ref in (None, "x", good.canonical, object()):
        with pytest.raises(nc.ContractError):
            r.register_policy(bad_ref, "alice", "ok")  # type: ignore[arg-type]
        with pytest.raises(nc.ContractError):
            r.reconcile_policy_registration(bad_ref)  # type: ignore[arg-type]
    for bad_hash in ("A" * 64, "a" * 63, 5, None):
        with pytest.raises(nc.ContractError):
            r.read_policy_status(bad_hash)  # type: ignore[arg-type]


def test_a_policy_without_a_maximum_lifetime_cannot_even_be_referenced():
    from tradeplat.market_data.network_authorization_contract import IncompletePolicy
    with pytest.raises(IncompletePolicy):
        ref(max_lifetime_s=None)


def test_an_incomplete_but_lifetime_bearing_policy_is_accepted_for_storage():
    assert snapshot_of(ref(hosts=(), endpoints=(), budget_per_min=None)).max_lifetime_s == 3600


# ---------- the registration decisions, with a fake session ----------

def test_a_new_policy_is_inserted_with_one_audit_entry_from_the_database_clock(monkeypatch):
    s = FakeSession()
    result = use(monkeypatch, s).register_policy(ref(), "alice", "first policy")
    assert result.created and result.record.snapshot == snapshot_of(ref()) and result.record.created_at == NOW
    assert len(s.added) == 1
    audit = s.added[0]
    assert (audit.actor, audit.action, audit.at) == ("alice", "network_policy_registered", NOW)
    assert audit.detail == {"policy_hash": ref().policy_hash, "capability": CAP.value, "reason": "first policy"}
    assert ref().canonical.decode() not in str(audit.detail)  # the bytes themselves are never audited


def test_an_identical_stored_policy_is_idempotent_and_writes_nothing_more(monkeypatch):
    s = FakeSession(row=row_of(ref(), created_at=NOW - timedelta(days=3)), conflict=True)
    result = use(monkeypatch, s).register_policy(ref(), "bob", "again")
    assert not result.created and result.record.created_at == NOW - timedelta(days=3) and s.added == []


@pytest.mark.parametrize("over", [{"max_lifetime_s": 60}, {"capability": "binance_ws_notify"},
                                  {"canonical_policy": b"{}"}, {"policy_hash": "a" * 64},
                                  {"created_at": datetime(2030, 1, 1)}])
def test_a_conflicting_or_corrupt_stored_row_is_never_success(monkeypatch, over):
    s = FakeSession(row=row_of(ref(), **over), conflict=True)
    with pytest.raises(CorruptHistory):
        use(monkeypatch, s).register_policy(ref(), "alice", "again")
    assert s.added == []


def test_a_conflict_with_no_visible_row_is_corrupt_not_success(monkeypatch):
    with pytest.raises(CorruptHistory):
        use(monkeypatch, FakeSession(row=None, conflict=True)).register_policy(ref(), "alice", "x")


def test_a_different_policy_with_the_same_capability_is_a_separate_snapshot(monkeypatch):
    other = ref(hosts=("z.example.test",))
    assert other.policy_hash != ref().policy_hash
    s = FakeSession()
    assert use(monkeypatch, s).register_policy(other, "alice", "second").created


def test_an_unknown_commit_carries_the_reference_and_is_not_retried(monkeypatch):
    calls = []

    def txn(engine, *, read_only=False):
        calls.append(1)
        raise UnknownCommitOutcome()
    monkeypatch.setattr(repo, "_txn", txn)
    r = ref()
    with pytest.raises(UnknownCommitOutcome) as caught:
        NetworkPolicyRepository(fake_pg_engine()).register_policy(r, "alice", "x")
    assert caught.value.ref is r and calls == [1]


# ---------- read and reconciliation, with a fake session ----------

def test_status_returns_a_verified_record_or_none(monkeypatch):
    r = ref()
    got = use(monkeypatch, FakeSession(row=row_of(r))).read_policy_status(r.policy_hash)
    assert got and got.snapshot == snapshot_of(r) and got.created_at == NOW
    assert use(monkeypatch, FakeSession(row=None)).read_policy_status(r.policy_hash) is None
    with pytest.raises(CorruptHistory):
        use(monkeypatch, FakeSession(row=row_of(r, max_lifetime_s=61))).read_policy_status(r.policy_hash)


def test_reconciliation_classifies_found_not_found_and_indeterminate(monkeypatch):
    r = ref()
    found = use(monkeypatch, FakeSession(row=row_of(r))).reconcile_policy_registration(r)
    assert found == ReconciliationResult(Reconciled.FOUND, Detail.MATCH)
    absent = use(monkeypatch, FakeSession(row=None)).reconcile_policy_registration(r)
    assert absent == ReconciliationResult(Reconciled.NOT_FOUND, Detail.KEY_ABSENT)
    corrupt = use(monkeypatch, FakeSession(row=row_of(r, max_lifetime_s=61))).reconcile_policy_registration(r)
    assert corrupt == ReconciliationResult(Reconciled.INDETERMINATE, Detail.CORRUPT)


@pytest.mark.parametrize("error", [DatabaseUnavailable, LockTimeout, StatementTimeout, UnknownCommitOutcome])
def test_an_unreadable_database_is_indeterminate_never_not_found(monkeypatch, error):
    def txn(engine, *, read_only=False):
        raise error()
    monkeypatch.setattr(repo, "_txn", txn)
    got = NetworkPolicyRepository(fake_pg_engine()).reconcile_policy_registration(ref())
    assert got == ReconciliationResult(Reconciled.INDETERMINATE, Detail.UNAVAILABLE)


# ---------- error classification (no database) ----------

class Driver(Exception):
    def __init__(self, sqlstate=None, text="boom"):
        super().__init__(text)
        self.sqlstate = sqlstate


def dbapi(kind, sqlstate=None):
    return kind("SELECT secret FROM t WHERE password = 'hunter2'", {"p": "hunter2"},
                Driver(sqlstate, "FATAL: password authentication failed for user alice at /var/secret/path"))


@pytest.mark.parametrize("exc, expected", [
    (dbapi(OperationalError, "55P03"), LockTimeout), (dbapi(OperationalError, "40P01"), LockTimeout),
    (dbapi(OperationalError, "57014"), StatementTimeout), (dbapi(IntegrityError, "23505"), OperationConflict),
    (dbapi(IntegrityError, "23514"), InternalSchemaMismatch), (dbapi(IntegrityError, "23503"), InternalSchemaMismatch),
    (dbapi(ProgrammingError, "42P01"), InternalSchemaMismatch), (dbapi(DBAPIError, "22001"), InternalSchemaMismatch),
    (dbapi(OperationalError, None), DatabaseUnavailable), (dbapi(OperationalError, "08006"), DatabaseUnavailable),
    (dbapi(OperationalError, "57P01"), DatabaseUnavailable), (dbapi(OperationalError, "25P03"), DatabaseUnavailable),
    (dbapi(DBAPIError, "XX000"), DatabaseUnavailable)])
def test_errors_are_classified_by_sqlstate_without_leaking(exc, expected):
    error = txn.classify(exc, committing=False)
    assert type(error) is expected
    for secret in ("hunter2", "password", "alice", "/var/secret", "SELECT", "FATAL"):
        assert secret not in str(error) and secret not in repr(error)


def test_after_commit_was_requested_every_database_failure_is_an_unknown_outcome():
    for state in (None, "08006", "40001", "23505", "42P01", "57014", "55P03", "XX000"):
        assert type(txn.classify(dbapi(OperationalError, state), committing=True)) is UnknownCommitOutcome


def test_the_timeouts_are_the_request_gates_own_values():
    assert (txn.LOCK_TIMEOUT_MS, txn.STATEMENT_TIMEOUT_MS, txn.IDLE_IN_TRANSACTION_TIMEOUT_MS) == (
        provider_gate.LOCK_TIMEOUT_MS, provider_gate.STATEMENT_TIMEOUT_MS,
        provider_gate.IDLE_IN_TRANSACTION_TIMEOUT_MS)


# ---------- source safety ----------

def test_the_module_has_no_network_gate_state_authorization_or_session_surface():
    text_ = SOURCE.read_text(encoding="utf-8").lower()
    for needle in ("httpx", "socket", "requests", "urllib", "os.environ", "getenv", "provider_state", "providerstate",
                   "provider_gate", "provider_clearance", "deployment", "networkauthorization",
                   "network_authorization(", "transport", "trading", "random", "uuid"):
        assert needle not in text_, needle
    public = {n for n in dir(NetworkPolicyRepository) if not n.startswith("_")}
    assert public == {"register_policy", "read_policy_status", "reconcile_policy_registration"}
    for name in public:
        sig = str(inspect.signature(getattr(NetworkPolicyRepository, name)))
        assert "Session" not in sig and "Connection" not in sig and "Callable" not in sig
    assert not hasattr(NetworkPolicyRepository(fake_pg_engine()), "engine")
    assert not any(isinstance(v, (type(lambda: 0),)) and "import" in n for n, v in vars(repo).items())


def test_nothing_runs_on_import():
    tree_text = SOURCE.read_text(encoding="utf-8")
    assert "\nregister_policy(" not in tree_text and "if __name__" not in tree_text


# ---------- PostgreSQL (CI only) ----------

@pytest.fixture
def engine(postgres_db):
    e = create_engine(postgres_db)
    yield e
    e.dispose()  # before postgres_db downgrades the schema


def sql(engine, statement, **params):
    with engine.begin() as c:
        result = c.execute(text(statement), params)
        return result.all() if result.returns_rows else []


def counts(engine):
    return {t: sql(engine, f"SELECT count(*) FROM {t}")[0][0]  # noqa: S608  (fixed table names)
            for t in ("network_policy_snapshot", "audit_log", "network_deployment", "network_authorization",
                      "network_authorization_event")}


INSERT_ROW = ("INSERT INTO network_policy_snapshot (policy_hash, capability, canonical_policy, max_lifetime_s, "
              "created_at) VALUES (:h, :c, :b, :life, {at})")


def insert_row(conn_or_engine, r, life=3600, at="clock_timestamp()"):
    statement = text(INSERT_ROW.format(at=at))
    params = dict(h=r.policy_hash, c=CAP.value, b=r.canonical, life=life)
    if hasattr(conn_or_engine, "begin") and not hasattr(conn_or_engine, "execute"):
        with conn_or_engine.begin() as c:
            c.execute(statement, params)
    else:
        conn_or_engine.execute(statement, params)


def test_pg_registration_stores_the_exact_bytes_and_one_audit_entry(engine):
    r = ref()
    result = NetworkPolicyRepository(engine).register_policy(r, "alice", "first policy")
    assert result.created and result.record.snapshot == snapshot_of(r)
    (h, cap, raw, life, created), = sql(
        engine, "SELECT policy_hash, capability, canonical_policy, max_lifetime_s, created_at "
                "FROM network_policy_snapshot")
    assert (h, cap, bytes(raw), life) == (r.policy_hash, CAP.value, r.canonical, 3600)
    assert created == result.record.created_at and created.utcoffset() == timedelta(0)
    audit = sql(engine, "SELECT actor, action, detail FROM audit_log")
    assert audit == [("alice", "network_policy_registered",
                      {"policy_hash": r.policy_hash, "capability": CAP.value, "reason": "first policy"})]
    assert r.canonical.decode() not in str(audit)


def test_pg_an_identical_registration_is_idempotent_and_adds_no_audit_entry(engine):
    r, repository = ref(), NetworkPolicyRepository(engine)
    first = repository.register_policy(r, "alice", "first")
    again = NetworkPolicyRepository(engine).register_policy(r, "bob", "second")  # a new instance: a restart
    assert first.created and not again.created and again.record == first.record
    assert counts(engine)["network_policy_snapshot"] == 1 and counts(engine)["audit_log"] == 1


def test_pg_an_incomplete_but_lifetime_bearing_policy_is_stored(engine):
    r = ref(hosts=(), endpoints=(), budget_per_min=None)
    assert NetworkPolicyRepository(engine).register_policy(r, "alice", "draft").created
    assert counts(engine)["network_policy_snapshot"] == 1


def test_pg_a_stored_row_that_disagrees_is_corrupt_and_is_never_overwritten(engine):
    r, repository = ref(), NetworkPolicyRepository(engine)
    insert_row(engine, r, life=60)  # the same bytes and hash, but a lifetime the bytes do not encode
    with pytest.raises(CorruptHistory):
        repository.register_policy(r, "alice", "again")
    with pytest.raises(CorruptHistory):
        repository.read_policy_status(r.policy_hash)
    assert repository.reconcile_policy_registration(r) == ReconciliationResult(Reconciled.INDETERMINATE, Detail.CORRUPT)
    assert sql(engine, "SELECT max_lifetime_s FROM network_policy_snapshot") == [(60,)]
    assert counts(engine)["audit_log"] == 0


def test_pg_a_failed_audit_write_rolls_the_snapshot_back(engine):
    sql(engine, "ALTER TABLE audit_log RENAME TO audit_log_hidden")
    try:
        with pytest.raises(InternalSchemaMismatch):
            NetworkPolicyRepository(engine).register_policy(ref(), "alice", "x")
    finally:
        sql(engine, "ALTER TABLE audit_log_hidden RENAME TO audit_log")
    assert counts(engine)["network_policy_snapshot"] == 0


def test_pg_concurrent_identical_registrations_create_exactly_one_snapshot(engine):
    r = ref()
    barrier = threading.Barrier(2)

    def go(name):
        barrier.wait()
        return NetworkPolicyRepository(engine).register_policy(r, name, "race")
    with ThreadPoolExecutor(2) as pool:
        results = [f.result() for f in [pool.submit(go, "alice"), pool.submit(go, "bob")]]
    assert sorted(x.created for x in results) == [False, True]
    assert results[0].record == results[1].record
    assert counts(engine)["network_policy_snapshot"] == 1 and counts(engine)["audit_log"] == 1


def test_pg_status_and_reconciliation_are_read_only(engine):
    r, repository = ref(), NetworkPolicyRepository(engine)
    assert repository.read_policy_status(r.policy_hash) is None
    assert repository.reconcile_policy_registration(r) == ReconciliationResult(Reconciled.NOT_FOUND, Detail.KEY_ABSENT)
    assert counts(engine)["network_policy_snapshot"] == 0 and counts(engine)["audit_log"] == 0
    stored = repository.register_policy(r, "alice", "x")
    before = counts(engine)
    assert repository.read_policy_status(r.policy_hash) == stored.record
    assert repository.reconcile_policy_registration(r) == ReconciliationResult(Reconciled.FOUND, Detail.MATCH)
    assert counts(engine) == before
    with pytest.raises(DatabaseUnavailable):  # the read-only transaction refuses a write
        with repo._txn(engine, read_only=True) as s:
            s.execute(text("INSERT INTO audit_log (at, actor, action, detail) VALUES (now(), 'x', 'y', '{}')"))
    assert counts(engine) == before


def test_pg_microseconds_and_utc_survive_a_round_trip(engine):
    r = ref()
    insert_row(engine, r, at="TIMESTAMPTZ '2030-01-01 12:00:00.123456+00'")
    got = NetworkPolicyRepository(engine).read_policy_status(r.policy_hash)
    assert got and got.created_at == NOW and got.created_at.utcoffset() == timedelta(0)
    fresh = NetworkPolicyRepository(engine).register_policy(ref(hosts=("q.example.test",)), "alice", "x")
    assert fresh.record.created_at.utcoffset() == timedelta(0)


def test_pg_a_commit_that_fails_before_persisting_is_unknown_and_reconciles_as_not_found(engine):
    r, repository = ref(), NetworkPolicyRepository(engine)

    def boom(conn):
        raise OperationalError("COMMIT", {}, Driver(None, "connection lost"))
    event.listen(engine, "commit", boom)
    try:
        with pytest.raises(UnknownCommitOutcome) as caught:
            repository.register_policy(r, "alice", "x")
    finally:
        event.remove(engine, "commit", boom)
    assert caught.value.ref is r and counts(engine)["network_policy_snapshot"] == 0
    assert repository.reconcile_policy_registration(r) == ReconciliationResult(Reconciled.NOT_FOUND, Detail.KEY_ABSENT)


def test_pg_a_commit_whose_acknowledgement_is_lost_is_unknown_and_reconciles_as_found(engine, monkeypatch):
    r, repository = ref(), NetworkPolicyRepository(engine)
    real = engine.dialect.do_commit

    def lost(dbapi_connection):
        real(dbapi_connection)
        raise OperationalError("COMMIT", {}, Driver(None, "acknowledgement lost"))
    monkeypatch.setattr(engine.dialect, "do_commit", lost)
    with pytest.raises(UnknownCommitOutcome) as caught:
        repository.register_policy(r, "alice", "x")
    monkeypatch.undo()
    assert caught.value.ref is r
    assert repository.reconcile_policy_registration(r) == ReconciliationResult(Reconciled.FOUND, Detail.MATCH)
    again = repository.register_policy(r, "alice", "x")  # an explicit, key-checked repeat is idempotent
    assert not again.created and counts(engine)["network_policy_snapshot"] == 1 and counts(engine)["audit_log"] == 1


def test_pg_a_database_outage_fails_closed_and_reconciles_as_indeterminate(postgres_db):
    bad = create_engine(make_url(postgres_db).set(port=1), connect_args={"connect_timeout": 2})
    try:
        repository, r = NetworkPolicyRepository(bad), ref()
        with pytest.raises(DatabaseUnavailable):
            repository.register_policy(r, "alice", "x")
        with pytest.raises(DatabaseUnavailable):
            repository.read_policy_status(r.policy_hash)
        assert repository.reconcile_policy_registration(r) == ReconciliationResult(Reconciled.INDETERMINATE,
                                                                                  Detail.UNAVAILABLE)
    finally:
        bad.dispose()


def test_pg_a_held_conflicting_insert_makes_registration_time_out_without_changing_anything(engine, monkeypatch):
    monkeypatch.setattr(txn, "LOCK_TIMEOUT_MS", 300)
    r = ref()
    with engine.connect() as holder:
        insert_row(holder, r)  # uncommitted: the same primary key is held by another transaction
        with pytest.raises(LockTimeout):
            NetworkPolicyRepository(engine).register_policy(r, "alice", "x")
        holder.rollback()
    assert counts(engine)["network_policy_snapshot"] == 0 and counts(engine)["audit_log"] == 0


def test_pg_real_sqlstates_become_the_fixed_errors(engine, monkeypatch):
    monkeypatch.setattr(txn, "STATEMENT_TIMEOUT_MS", 50)
    with pytest.raises(StatementTimeout):
        with repo._txn(engine) as s:
            s.execute(text("SELECT pg_sleep(2)"))
    monkeypatch.undo()
    r = ref()
    insert_row(engine, r)
    with pytest.raises(OperationConflict) as conflict:  # 23505 outside the ON CONFLICT path
        with repo._txn(engine) as s:
            s.execute(text(INSERT_ROW.format(at="clock_timestamp()")), dict(h=r.policy_hash, c=CAP.value,
                                                                           b=r.canonical, life=3600))
    with pytest.raises(InternalSchemaMismatch) as mismatch:  # 23514: a check constraint
        with repo._txn(engine) as s:
            s.execute(text(INSERT_ROW.format(at="clock_timestamp()")),
                      dict(h="f" * 64, c=CAP.value, b=b"x", life=3600))
    for error in (conflict.value, mismatch.value):
        assert not any(w in str(error) for w in ("network_policy_snapshot", "INSERT", "DETAIL", "violates"))


def test_pg_registration_touches_no_provider_authorization_or_deployment_state(engine):
    before = sql(engine, "SELECT * FROM provider_state ORDER BY provider")
    NetworkPolicyRepository(engine).register_policy(ref(), "alice", "x")
    assert sql(engine, "SELECT * FROM provider_state ORDER BY provider") == before and len(before) == 3
    c = counts(engine)
    assert (c["network_deployment"], c["network_authorization"], c["network_authorization_event"]) == (0, 0, 0)
