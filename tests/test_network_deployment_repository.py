"""Deployment provisioning and rotation repository (M2-C8e-3c). Part 1 is offline (a recording fake session, no
connection). Part 2 needs real PostgreSQL and is skipped locally without TEST_POSTGRES_URL (it runs in CI)."""
import dataclasses
import inspect
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, event, text
from sqlalchemy.exc import OperationalError

from tests.test_network_policy_repository import Driver, fake_pg_engine
from tradeplat.market_data import _network_repository_txn as txn
from tradeplat.market_data import network_deployment_repository as repo
from tradeplat.market_data import network_policy_repository
from tradeplat.market_data.network_authorization_contract import (
    CorruptHistory,
    DatabaseUnavailable,
    DeploymentRef,
    Detail,
    InternalSchemaMismatch,
    LockTimeout,
    MissingDeployment,
    OperationConflict,
    OperationKind,
    Reconciled,
    ReconciliationResult,
    StatementTimeout,
    UnknownCommitOutcome,
    UnsupportedBackend,
    confirmation_phrase,
)
from tradeplat.market_data.network_capabilities import MAX_INT, ContractError
from tradeplat.market_data.network_deployment_repository import NetworkDeploymentRepository

SOURCE = Path(repo.__file__)
NOW = datetime(2030, 1, 1, 12, 0, 0, 123456, tzinfo=UTC)
D1 = "123e4567-e89b-42d3-a456-426614174001"
D2 = "123e4567-e89b-42d3-a456-426614174002"
D3 = "123e4567-e89b-42d3-a456-426614174003"
PROV, ROT = OperationKind.DEPLOYMENT_PROVISION, OperationKind.DEPLOYMENT_ROTATE


def prov(dep: str = D1, operator: str = "alice", reason: str = "first", gen: int | None = None) -> DeploymentRef:
    return DeploymentRef(PROV, dep, operator, reason, gen)


def rot(dep: str = D2, operator: str = "alice", reason: str = "next", gen: int | None = None) -> DeploymentRef:
    return DeploymentRef(ROT, dep, operator, reason, gen)


def row(gen: int, dep: str, operator: str = "alice", reason: str = "first", created_at: datetime = NOW):
    return SimpleNamespace(generation=gen, deployment_id=dep, provisioned_by=operator, reason=reason,
                           created_at=created_at)


class FakeResult:
    def __init__(self, items=(), scalar=None):
        self.items, self.scalar = list(items), scalar

    def first(self):
        return self.items[0] if self.items else None

    def all(self):
        return self.items

    def scalar_one(self):
        return self.scalar


class FakeSession:
    """Answers what the repository asks, and records the ORDER of everything it was asked."""
    def __init__(self, rows=(), missing_provider=None):
        self.rows, self.missing, self.events, self.audits, self.inserted = list(rows), missing_provider, [], [], []

    def execute(self, stmt, *a, **k):
        sql = str(stmt)
        if "FOR UPDATE" in sql:
            name = a[0]["name"]
            self.events.append(("lock", name))
            return FakeResult([] if name == self.missing else [(name,)])
        if stmt.__class__.__name__ == "Insert":
            self.events.append(("insert",))
            self.inserted.append(stmt.compile().params)
            return FakeResult()
        if "clock_timestamp" in sql:
            self.events.append(("clock",))
            return FakeResult(scalar=NOW)
        if "count(" in sql:  # status: the highest row and the count, one statement
            self.events.append(("status",))
            top = max(self.rows, key=lambda r: r.generation, default=None)
            return FakeResult([] if top is None else [(top, len(self.rows))])
        if "max(" in sql:  # reconciliation: the row of one key and the highest generation, one statement
            self.events.append(("reconcile",))
            wanted = next(iter(stmt.compile().params.values()))
            top = max((r.generation for r in self.rows), default=None)
            return FakeResult([(r, top) for r in self.rows if r.deployment_id == wanted])
        raise AssertionError(sql)

    def scalars(self, stmt):
        self.events.append(("read",))
        return sorted(self.rows, key=lambda r: r.generation)

    def add(self, obj):
        self.events.append(("audit",))
        self.audits.append(obj)


def use(monkeypatch, session):
    def fake(engine, *, read_only=False):
        from contextlib import contextmanager

        @contextmanager
        def cm():
            yield session
        return cm()
    monkeypatch.setattr(repo, "short_txn", fake)
    return NetworkDeploymentRepository(fake_pg_engine())


# ---------- construction and validation (no database access) ----------

def test_only_postgresql_engines_are_accepted():
    for bad in (create_engine("sqlite://"), None, "postgresql://x", object()):
        with pytest.raises(UnsupportedBackend):
            NetworkDeploymentRepository(bad)  # type: ignore[arg-type]
    assert NetworkDeploymentRepository(fake_pg_engine())


def test_invalid_operations_are_refused_before_any_database_access(monkeypatch):
    def forbidden(*a, **k):
        raise AssertionError("the database was touched")
    monkeypatch.setattr(repo, "short_txn", forbidden)
    r = NetworkDeploymentRepository(fake_pg_engine())
    good = prov()
    phrase = confirmation_phrase(good)
    for bad in ("", phrase.lower(), phrase + " ", f"ROTATE DEPLOYMENT {D1}", None, 5):
        with pytest.raises(ContractError):
            r.provision_deployment(good, bad)  # type: ignore[arg-type]
    with pytest.raises(ContractError):
        r.provision_deployment(rot(), confirmation_phrase(rot()))  # the wrong method for the kind
    with pytest.raises(ContractError):
        r.rotate_deployment(good, phrase)
    for not_a_ref in (None, "x", object()):
        for call in (r.provision_deployment, r.rotate_deployment):
            with pytest.raises(ContractError):
                call(not_a_ref, "x")  # type: ignore[arg-type]
        with pytest.raises(ContractError):
            r.reconcile_deployment_operation(not_a_ref)  # type: ignore[arg-type]
    with pytest.raises(ContractError):
        r.provision_deployment(prov(gen=2), "x")  # a provision cannot name another generation (refused at construction)


def test_the_generation_in_the_confirmation_binds_the_command():
    ref = rot(gen=4)
    assert confirmation_phrase(ref) == f"ROTATE DEPLOYMENT {D2} GENERATION 4"
    assert confirmation_phrase(rot()) == f"ROTATE DEPLOYMENT {D2}"
    assert confirmation_phrase(rot()) != confirmation_phrase(ref)


# ---------- locking and ordering ----------

def test_the_three_provider_rows_are_locked_in_the_fixed_order_before_anything_else_is_read(monkeypatch):
    s = FakeSession()
    use(monkeypatch, s).provision_deployment(prov(), confirmation_phrase(prov()))
    assert [e[1] for e in s.events if e[0] == "lock"] == ["binance_spot", "binance_ws_notify",
                                                         "coingecko_rest_metadata"]
    assert repo.LOCK_ORDER == ("binance_spot", "binance_ws_notify", "coingecko_rest_metadata")
    kinds = [e[0] for e in s.events]
    assert kinds == ["lock", "lock", "lock", "read", "clock", "insert", "audit"]  # locks, THEN rows, THEN the clock


def test_a_missing_provider_row_refuses_and_reads_nothing_further(monkeypatch):
    for gone in repo.LOCK_ORDER:
        s = FakeSession(missing_provider=gone)
        with pytest.raises(InternalSchemaMismatch):
            use(monkeypatch, s).provision_deployment(prov(), confirmation_phrase(prov()))
        assert s.inserted == [] and s.audits == [] and ("read",) not in s.events
        assert [e for e in s.events if e[0] == "lock"][-1] == ("lock", gone)  # it stops at the missing row


# ---------- provisioning decisions ----------

def test_the_first_deployment_is_generation_one_with_the_database_clock_and_one_audit(monkeypatch):
    s = FakeSession()
    got = use(monkeypatch, s).provision_deployment(prov(), confirmation_phrase(prov()))
    assert got.created and got.is_highest
    assert (got.deployment.generation, got.deployment.deployment_id, got.deployment.operator,
            got.deployment.reason, got.deployment.created_at) == (1, D1, "alice", "first", NOW)
    assert s.inserted[0]["generation"] == 1 and s.inserted[0]["created_at"] == NOW
    (audit,) = s.audits
    assert (audit.actor, audit.action, audit.at) == ("alice", "network_deployment_provisioned", NOW)
    assert audit.detail == {"generation": 1, "deployment_id": D1, "operation": "PROVISION", "reason": "first"}


def test_an_identical_repeat_writes_nothing(monkeypatch):
    s = FakeSession([row(1, D1, created_at=NOW - timedelta(days=2))])
    got = use(monkeypatch, s).provision_deployment(prov(), confirmation_phrase(prov()))
    assert not got.created and got.is_highest and got.deployment.created_at == NOW - timedelta(days=2)
    assert s.inserted == [] and s.audits == []


@pytest.mark.parametrize("rows, ref", [
    ([row(1, D1, "bob")], prov()),  # same identity, different operator
    ([row(1, D1, reason="other")], prov()),
    ([row(1, D2)], prov()),  # a different generation-1 identity already exists
    ([row(1, D2), row(2, D1)], prov()),  # the same identity exists, but as a later generation
    ([row(1, D2), row(2, D3)], prov()),  # a later identity exists: provisioning is initial only
])
def test_any_other_state_refuses_a_provision(monkeypatch, rows, ref):
    s = FakeSession(rows)
    with pytest.raises(OperationConflict):
        use(monkeypatch, s).provision_deployment(ref, confirmation_phrase(ref))
    assert s.inserted == [] and s.audits == []


# ---------- rotation decisions ----------

def test_a_rotation_needs_an_existing_deployment(monkeypatch):
    s = FakeSession()
    with pytest.raises(MissingDeployment):
        use(monkeypatch, s).rotate_deployment(rot(), confirmation_phrase(rot()))
    assert s.inserted == [] and s.audits == []


def test_a_rotation_allocates_the_next_generation_under_the_locks(monkeypatch):
    s = FakeSession([row(1, D1), row(2, D2)])
    ref = rot(D3, reason="again")
    got = use(monkeypatch, s).rotate_deployment(ref, confirmation_phrase(ref))
    assert got.created and got.is_highest and got.deployment.generation == 3
    assert s.inserted[0]["generation"] == 3 and s.inserted[0]["deployment_id"] == D3
    (audit,) = s.audits
    assert audit.action == "network_deployment_rotated" and audit.at == NOW
    assert audit.detail == {"generation": 3, "deployment_id": D3, "operation": "ROTATE", "reason": "again"}


def test_the_expected_generation_is_a_compare_and_set(monkeypatch):
    for expected, ok in ((2, True), (3, False), (5, False)):
        s = FakeSession([row(1, D1)])
        ref = rot(D2, gen=expected)
        if ok:
            assert use(monkeypatch, s).rotate_deployment(ref, confirmation_phrase(ref)).deployment.generation == 2
        else:
            with pytest.raises(OperationConflict):
                use(monkeypatch, s).rotate_deployment(ref, confirmation_phrase(ref))
            assert s.inserted == [] and s.audits == []


def test_a_repeat_of_a_superseded_rotation_is_found_but_not_highest_and_never_reapplied(monkeypatch):
    s = FakeSession([row(1, D1), row(2, D2, reason="next"), row(3, D3, reason="later")])
    got = use(monkeypatch, s).rotate_deployment(rot(D2), confirmation_phrase(rot(D2)))
    assert not got.created and not got.is_highest and got.deployment.generation == 2
    assert s.inserted == [] and s.audits == []
    top = use(monkeypatch, FakeSession([row(1, D1), row(2, D2, reason="next")]))
    again = top.rotate_deployment(rot(D2), confirmation_phrase(rot(D2)))
    assert not again.created and again.is_highest


@pytest.mark.parametrize("rows, ref", [
    ([row(1, D1), row(2, D2, "bob", "next")], rot()),  # same identity, other operator
    ([row(1, D1), row(2, D2, reason="x")], rot()),
    ([row(1, D1), row(2, D2, reason="next")], rot(gen=3)),  # the identity exists at another generation
    ([row(1, D1, reason="first")], rot(D1, reason="first")),  # a provisioning row can never be a rotation
])
def test_a_conflicting_reuse_of_an_identity_is_refused(monkeypatch, rows, ref):
    s = FakeSession(rows)
    with pytest.raises(OperationConflict):
        use(monkeypatch, s).rotate_deployment(ref, confirmation_phrase(ref))
    assert s.inserted == [] and s.audits == []


def test_the_generation_space_cannot_overflow(monkeypatch):
    s = FakeSession([row(MAX_INT, D1)])
    with pytest.raises(OperationConflict):
        use(monkeypatch, s).rotate_deployment(rot(), confirmation_phrase(rot()))


@pytest.mark.parametrize("rows", [
    [row(2, D1), row(1, D2)],  # not increasing (the fake sorts, so give equal generations instead below)
    [row(1, D1), row(1, D2)],
])
def test_inconsistent_stored_history_is_corrupt(monkeypatch, rows):
    fake = FakeSession(rows)
    fake.scalars = lambda stmt: rows  # type: ignore[method-assign]  # unsorted on purpose
    with pytest.raises(CorruptHistory):
        use(monkeypatch, fake).rotate_deployment(rot(D3), confirmation_phrase(rot(D3)))


def test_a_malformed_stored_row_is_corrupt_never_converted(monkeypatch):
    for bad in (row(1, D1, created_at=datetime(2030, 1, 1)), row(1, "not-a-uuid"), row(0, D1), row(1, D1, "  ")):
        with pytest.raises(CorruptHistory):
            use(monkeypatch, FakeSession([bad])).provision_deployment(prov(), confirmation_phrase(prov()))


def test_an_unknown_commit_carries_the_reference_and_is_not_retried(monkeypatch):
    calls = []

    def fake(engine, *, read_only=False):
        calls.append(1)
        raise UnknownCommitOutcome()
    monkeypatch.setattr(repo, "short_txn", fake)
    ref = rot()
    with pytest.raises(UnknownCommitOutcome) as caught:
        NetworkDeploymentRepository(fake_pg_engine()).rotate_deployment(ref, confirmation_phrase(ref))
    assert caught.value.ref is ref and calls == [1]


# ---------- status and reconciliation (one statement each) ----------

def test_status_is_one_statement_and_read_only(monkeypatch):
    s = FakeSession([row(1, D1), row(2, D2)])
    got = use(monkeypatch, s).read_deployment_status()
    assert got.count == 2 and got.highest and got.highest.deployment_id == D2 and s.events == [("status",)]
    assert use(monkeypatch, FakeSession()).read_deployment_status() == repo.DeploymentStatus(None, 0)


def test_reconciliation_classifies_and_reports_is_highest_from_the_same_statement(monkeypatch):
    rows = [row(1, D1), row(2, D2, reason="next"), row(3, D3, reason="later")]
    s = FakeSession(rows)
    r = use(monkeypatch, s)
    top = r.reconcile_deployment_operation(rot(D3, reason="later"))
    assert top == repo.DeploymentReconciliation(ReconciliationResult(Reconciled.FOUND, Detail.MATCH), True)
    old = r.reconcile_deployment_operation(rot(D2))
    assert old == repo.DeploymentReconciliation(ReconciliationResult(Reconciled.FOUND, Detail.MATCH), False)
    first = r.reconcile_deployment_operation(prov())
    assert first.result.state is Reconciled.FOUND and first.is_highest is False
    missing = r.reconcile_deployment_operation(rot("123e4567-e89b-42d3-a456-426614174099"))
    assert missing == repo.DeploymentReconciliation(ReconciliationResult(Reconciled.NOT_FOUND, Detail.KEY_ABSENT), None)
    assert s.events == [("reconcile",)] * 4  # exactly one statement per call, no write


@pytest.mark.parametrize("ref", [rot(D2, "bob"), rot(D2, reason="x"), rot(D2, gen=3), prov(D2)])
def test_a_same_key_with_different_fields_or_kind_is_a_conflict_not_found(monkeypatch, ref):
    got = use(monkeypatch, FakeSession([row(1, D1), row(2, D2, reason="next")])).reconcile_deployment_operation(ref)
    assert got == repo.DeploymentReconciliation(ReconciliationResult(Reconciled.INDETERMINATE, Detail.KEY_CONFLICT),
                                                None)


def test_an_inconsistent_snapshot_is_indeterminate(monkeypatch):
    s = FakeSession([row(2, D2, reason="next")])
    original = s.execute

    def lying(stmt, *a, **k):  # the highest generation is lower than the row itself: impossible in one snapshot
        got = original(stmt, *a, **k)
        return FakeResult([(r, 1) for r, _ in got.items]) if "max(" in str(stmt) else got
    s.execute = lying  # type: ignore[method-assign]
    got = use(monkeypatch, s).reconcile_deployment_operation(rot(D2))
    assert got == repo.DeploymentReconciliation(ReconciliationResult(Reconciled.INDETERMINATE, Detail.CORRUPT), None)


@pytest.mark.parametrize("error", [DatabaseUnavailable, LockTimeout, StatementTimeout, UnknownCommitOutcome])
def test_an_unreadable_database_is_indeterminate_never_not_found(monkeypatch, error):
    def fake(engine, *, read_only=False):
        raise error()
    monkeypatch.setattr(repo, "short_txn", fake)
    got = NetworkDeploymentRepository(fake_pg_engine()).reconcile_deployment_operation(rot())
    assert got.result == ReconciliationResult(Reconciled.INDETERMINATE, Detail.UNAVAILABLE) and got.is_highest is None


# ---------- shared transaction helper ----------

def test_the_policy_repository_still_uses_the_same_helper_and_timeouts():
    assert network_policy_repository._txn is txn.short_txn
    assert network_policy_repository._db_now is txn.db_now
    assert (txn.LOCK_TIMEOUT_MS, txn.STATEMENT_TIMEOUT_MS, txn.IDLE_IN_TRANSACTION_TIMEOUT_MS) == (2000, 5000, 10000)
    source = Path(txn.__file__).read_text(encoding="utf-8")
    assert "READ COMMITTED" in source and "committing = True" in source
    assert source.index("s.flush()") < source.index("committing = True")  # COMMIT is requested only after the flush


def test_a_failure_before_commit_is_classified_and_after_commit_is_unknown():
    err = OperationalError("SELECT 1", {}, Driver("57014", "canceling statement"))
    assert type(txn.classify(err, committing=False)) is StatementTimeout
    assert type(txn.classify(err, committing=True)) is UnknownCommitOutcome


# ---------- source safety ----------

def test_the_module_has_no_network_gate_authorization_or_session_surface():
    text_ = SOURCE.read_text(encoding="utf-8").lower()
    for needle in ("httpx", "socket", "requests", "urllib", "os.environ", "getenv", "provider_gate",
                   "provider_clearance", "allowed_providers", "validate_provider", "uuid4", "import uuid", "random",
                   "networkauthorizationrow", "networkpolicysnapshot", "transport", "trading", "while ", "sleep"):
        assert needle not in text_, needle
    public = {n for n in dir(NetworkDeploymentRepository) if not n.startswith("_")}
    assert public == {"provision_deployment", "rotate_deployment", "read_deployment_status",
                      "reconcile_deployment_operation"}
    for name in public:
        sig = str(inspect.signature(getattr(NetworkDeploymentRepository, name)))
        assert "Session" not in sig and "Connection" not in sig and "Callable" not in sig
    assert not hasattr(NetworkDeploymentRepository(fake_pg_engine()), "engine")
    results = (repo.DeploymentResult, repo.DeploymentStatus, repo.DeploymentReconciliation)
    assert all(dataclasses.is_dataclass(r) and r.__dataclass_params__.frozen for r in results)  # type: ignore[attr-defined]


def test_the_helper_module_exposes_no_generic_callback_and_stays_free_of_network_code():
    source = Path(txn.__file__).read_text(encoding="utf-8").lower()
    for needle in ("httpx", "socket", "urllib", "os.environ", "getenv", "callback", "provider_state"):
        assert needle not in source, needle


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
            for t in ("network_deployment", "audit_log", "network_policy_snapshot", "network_authorization",
                      "network_authorization_event")}


def provider_rows(engine):
    return sql(engine, "SELECT * FROM provider_state ORDER BY provider")


def test_pg_initial_provisioning_stores_one_row_and_one_audit_entry(engine):
    before = provider_rows(engine)
    got = NetworkDeploymentRepository(engine).provision_deployment(prov(), confirmation_phrase(prov()))
    assert got.created and got.is_highest and got.deployment.generation == 1
    (gen, dep, who, why, created), = sql(engine, "SELECT generation, deployment_id, provisioned_by, reason, created_at "
                                                 "FROM network_deployment")
    assert (gen, dep, who, why) == (1, D1, "alice", "first")
    assert created == got.deployment.created_at and created.utcoffset() == timedelta(0)
    assert sql(engine, "SELECT actor, action, detail FROM audit_log") == [
        ("alice", "network_deployment_provisioned",
         {"generation": 1, "deployment_id": D1, "operation": "PROVISION", "reason": "first"})]
    assert provider_rows(engine) == before and len(before) == 3  # no provider restriction was touched
    c = counts(engine)
    assert (c["network_authorization"], c["network_authorization_event"], c["network_policy_snapshot"]) == (0, 0, 0)


def test_pg_an_identical_repeat_after_a_restart_adds_nothing(engine):
    first = NetworkDeploymentRepository(engine).provision_deployment(prov(), confirmation_phrase(prov()))
    again = NetworkDeploymentRepository(engine).provision_deployment(prov(), confirmation_phrase(prov()))
    assert not again.created and again.deployment == first.deployment
    assert counts(engine)["network_deployment"] == 1 and counts(engine)["audit_log"] == 1


def test_pg_a_conflicting_second_provision_is_refused(engine):
    repository = NetworkDeploymentRepository(engine)
    repository.provision_deployment(prov(), confirmation_phrase(prov()))
    other = prov(D2)
    with pytest.raises(OperationConflict):
        repository.provision_deployment(other, confirmation_phrase(other))
    assert counts(engine)["network_deployment"] == 1 and counts(engine)["audit_log"] == 1


def test_pg_rotations_allocate_consecutive_generations_and_history_stays_reconcilable(engine):
    repository = NetworkDeploymentRepository(engine)
    with pytest.raises(MissingDeployment):
        repository.rotate_deployment(rot(), confirmation_phrase(rot()))
    repository.provision_deployment(prov(), confirmation_phrase(prov()))
    second = repository.rotate_deployment(rot(D2), confirmation_phrase(rot(D2)))
    ref3 = rot(D3, reason="later", gen=3)
    third = repository.rotate_deployment(ref3, confirmation_phrase(ref3))
    assert (second.deployment.generation, third.deployment.generation) == (2, 3) and third.is_highest
    assert [r[0] for r in sql(engine, "SELECT generation FROM network_deployment ORDER BY generation")] == [1, 2, 3]
    status = repository.read_deployment_status()
    assert status.count == 3 and status.highest == third.deployment
    old = repository.reconcile_deployment_operation(rot(D2))
    assert old.result == ReconciliationResult(Reconciled.FOUND, Detail.MATCH) and old.is_highest is False
    assert repository.reconcile_deployment_operation(ref3).is_highest is True
    assert repository.reconcile_deployment_operation(prov()).is_highest is False
    repeat = repository.rotate_deployment(rot(D2), confirmation_phrase(rot(D2)))  # a superseded repeat is never applied
    assert not repeat.created and not repeat.is_highest
    stale = rot("123e4567-e89b-42d3-a456-426614174004", gen=3)  # the highest is already 3, so the next is 4
    with pytest.raises(OperationConflict):
        repository.rotate_deployment(stale, confirmation_phrase(stale))
    assert counts(engine)["network_deployment"] == 3 and counts(engine)["audit_log"] == 3


def test_pg_a_failed_audit_write_rolls_the_deployment_back(engine):
    sql(engine, "ALTER TABLE audit_log RENAME TO audit_log_hidden")
    try:
        with pytest.raises(InternalSchemaMismatch):
            NetworkDeploymentRepository(engine).provision_deployment(prov(), confirmation_phrase(prov()))
    finally:
        sql(engine, "ALTER TABLE audit_log_hidden RENAME TO audit_log")
    assert counts(engine)["network_deployment"] == 0


# A provider_state row that carries no restriction, marker or strike (the state the migrations insert it in).
NOT_PRISTINE = ("manual_block IS NOT FALSE OR ban_until IS NOT NULL OR cooldown_until IS NOT NULL OR strikes <> 0 "
                "OR requested_wait_s IS NOT NULL OR in_flight_holder IS NOT NULL OR in_flight_until IS NOT NULL "
                "OR in_flight_epoch <> 0")


def test_pg_a_missing_provider_row_refuses_and_is_never_created(engine):
    # Fail, never silently reset: only a pristine row may be deleted, because it is re-inserted pristine afterwards.
    assert sql(engine, f"SELECT provider FROM provider_state WHERE {NOT_PRISTINE}") == []  # noqa: S608
    assert sql(engine, "SELECT count(*) FROM provider_state WHERE provider = 'coingecko_rest_metadata'") == [(1,)]
    sql(engine, "DELETE FROM provider_state WHERE provider = 'coingecko_rest_metadata'")
    try:
        with pytest.raises(InternalSchemaMismatch):
            NetworkDeploymentRepository(engine).provision_deployment(prov(), confirmation_phrase(prov()))
        assert sql(engine, "SELECT count(*) FROM provider_state WHERE provider = 'coingecko_rest_metadata'") == [(0,)]
    finally:
        sql(engine, "INSERT INTO provider_state (provider, updated_at) VALUES ('coingecko_rest_metadata', now())")
    assert counts(engine)["network_deployment"] == 0 and counts(engine)["audit_log"] == 0


def test_pg_a_held_provider_row_makes_rotation_time_out_without_changing_anything(engine, monkeypatch):
    monkeypatch.setattr(txn, "LOCK_TIMEOUT_MS", 300)
    with engine.connect() as holder:
        holder.execute(text("SELECT provider FROM provider_state WHERE provider = 'coingecko_rest_metadata' "
                            "FOR UPDATE"))
        with pytest.raises(LockTimeout):
            NetworkDeploymentRepository(engine).provision_deployment(prov(), confirmation_phrase(prov()))
        holder.rollback()
    c = counts(engine)
    assert c["network_deployment"] == 0 and c["audit_log"] == 0


def test_pg_microseconds_and_utc_survive_a_round_trip(engine):
    sql(engine, "INSERT INTO network_deployment (generation, deployment_id, provisioned_by, reason, created_at) "
                "VALUES (1, :d, 'alice', 'first', TIMESTAMPTZ '2030-01-01 12:00:00.123456+00')", d=D1)
    got = NetworkDeploymentRepository(engine).read_deployment_status()
    assert got.highest and got.highest.created_at == NOW and got.highest.created_at.utcoffset() == timedelta(0)
    fresh = NetworkDeploymentRepository(engine).rotate_deployment(rot(D2), confirmation_phrase(rot(D2)))
    assert fresh.deployment.created_at.utcoffset() == timedelta(0)


def test_pg_status_and_reconciliation_are_read_only(engine):
    repository = NetworkDeploymentRepository(engine)
    assert repository.read_deployment_status() == repo.DeploymentStatus(None, 0)
    assert repository.reconcile_deployment_operation(prov()) == repo.DeploymentReconciliation(
        ReconciliationResult(Reconciled.NOT_FOUND, Detail.KEY_ABSENT), None)
    repository.provision_deployment(prov(), confirmation_phrase(prov()))
    before, providers = counts(engine), provider_rows(engine)
    assert repository.reconcile_deployment_operation(prov()).result.state is Reconciled.FOUND
    assert repository.reconcile_deployment_operation(prov(operator="eve")).result.detail is Detail.KEY_CONFLICT
    repository.read_deployment_status()
    assert counts(engine) == before and provider_rows(engine) == providers


def test_pg_a_commit_that_fails_before_persisting_is_unknown_and_reconciles_as_not_found(engine):
    repository, ref = NetworkDeploymentRepository(engine), prov()

    def boom(conn):
        raise OperationalError("COMMIT", {}, Driver(None, "connection lost"))
    event.listen(engine, "commit", boom)
    try:
        with pytest.raises(UnknownCommitOutcome) as caught:
            repository.provision_deployment(ref, confirmation_phrase(ref))
    finally:
        event.remove(engine, "commit", boom)
    assert caught.value.ref is ref and counts(engine)["network_deployment"] == 0
    assert repository.reconcile_deployment_operation(ref).result.state is Reconciled.NOT_FOUND


def test_pg_a_commit_whose_acknowledgement_is_lost_is_unknown_and_reconciles_as_found(engine, monkeypatch):
    repository, ref = NetworkDeploymentRepository(engine), prov()
    real = engine.dialect.do_commit

    def lost(dbapi_connection):
        real(dbapi_connection)
        raise OperationalError("COMMIT", {}, Driver(None, "acknowledgement lost"))
    monkeypatch.setattr(engine.dialect, "do_commit", lost)
    with pytest.raises(UnknownCommitOutcome) as caught:
        repository.provision_deployment(ref, confirmation_phrase(ref))
    monkeypatch.undo()
    assert caught.value.ref is ref
    assert repository.reconcile_deployment_operation(ref).result == ReconciliationResult(Reconciled.FOUND,
                                                                                         Detail.MATCH)
    again = repository.provision_deployment(ref, confirmation_phrase(ref))  # an explicit, key-checked repeat
    assert not again.created and counts(engine)["network_deployment"] == 1 and counts(engine)["audit_log"] == 1


def test_pg_a_database_outage_fails_closed_and_reconciles_as_indeterminate(postgres_db):
    from sqlalchemy.engine import make_url
    bad = create_engine(make_url(postgres_db).set(port=1), connect_args={"connect_timeout": 2})
    try:
        repository = NetworkDeploymentRepository(bad)
        with pytest.raises(DatabaseUnavailable):
            repository.provision_deployment(prov(), confirmation_phrase(prov()))
        with pytest.raises(DatabaseUnavailable):
            repository.read_deployment_status()
        got = repository.reconcile_deployment_operation(prov())
        assert got.result == ReconciliationResult(Reconciled.INDETERMINATE, Detail.UNAVAILABLE)
    finally:
        bad.dispose()
