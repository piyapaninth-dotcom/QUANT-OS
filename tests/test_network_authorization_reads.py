"""Authorization status and reconciliation (M2-C8e-4d-C). Part 1 is offline (a recording fake session, no connection).
Part 2 needs real PostgreSQL and is skipped locally without TEST_POSTGRES_URL (it runs in CI)."""
import dataclasses
import inspect
from contextlib import contextmanager, nullcontext
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, event, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import OperationalError

from tests.test_network_authorization_contract import CAP, D1, D2, policy
from tests.test_network_authorization_repository import (
    EXPECTED,
    HOUR,
    NOW,
    STATE_OF,
    FakeResult,
    FakeSession,
    Rows,
    activate,
    auth_row,
    counts,
    dep_row,
    event_row,
    provider_rows,
    ref,
    rev,
    revoke_pg,
    rotate,
    seed,
    snap_row,
    sql,
)
from tests.test_network_policy_repository import Driver, fake_pg_engine
from tradeplat.market_data import _network_repository_txn as txn
from tradeplat.market_data import network_authorization_repository as repo
from tradeplat.market_data.network_authorization_contract import (
    ActivationRef,
    DatabaseUnavailable,
    Detail,
    InternalSchemaMismatch,
    LockTimeout,
    PolicyRegisterRef,
    Reconciled,
    RestrictionState,
    RevocationRef,
    StatementTimeout,
    StatusCode,
    UnknownCommitOutcome,
    confirmation_phrase,
)
from tradeplat.market_data.network_authorization_repository import NetworkAuthorizationRepository
from tradeplat.market_data.network_capabilities import (
    Capability,
    ContractError,
    DeploymentIdentity,
    policy_hash,
    policy_to_canonical,
)
from tradeplat.market_data.network_policy_repository import NetworkPolicyRepository

RR = {"read_only": True, "isolation": "REPEATABLE READ"}


# ---------- the transaction helper (offline) ----------

class RecordingSession:
    """Stands in for sqlalchemy Session inside short_txn: records what the helper asked for."""
    log: list = []

    def __init__(self, bind):
        self.log.append(("bind", bind))

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def begin(self):
        return nullcontext()

    def execute(self, stmt, params=None):
        self.log.append(("execute", params))

    def flush(self):
        self.log.append(("flush",))


class StubEngine:
    def __init__(self):
        self.options = []

    def execution_options(self, **kw):
        self.options.append(kw)
        return "bound"


def run_helper(monkeypatch, **kw):
    RecordingSession.log = []
    monkeypatch.setattr(txn, "Session", RecordingSession)
    engine = StubEngine()
    with txn.short_txn(engine, **kw):  # type: ignore[arg-type]
        pass
    return engine, RecordingSession.log


def test_read_committed_read_write_stays_the_helper_default(monkeypatch):
    sig = inspect.signature(txn.short_txn)
    assert sig.parameters["isolation"].default == "READ COMMITTED" and sig.parameters["read_only"].default is False
    engine, log = run_helper(monkeypatch)
    assert engine.options == [{"isolation_level": "READ COMMITTED"}]
    params = [e[1] for e in log if e[0] == "execute"][0]
    assert params == {"lock": "2000ms", "stmt": "5000ms", "idle": "10000ms", "ro": "off"}  # timeouts unchanged


def test_repeatable_read_is_accepted_and_the_level_is_set_before_the_transaction(monkeypatch):
    engine, log = run_helper(monkeypatch, read_only=True, isolation="REPEATABLE READ")
    assert engine.options == [{"isolation_level": "REPEATABLE READ"}] and log[0] == ("bind", "bound")
    assert [e[1] for e in log if e[0] == "execute"][0]["ro"] == "on"


def test_any_other_isolation_is_refused_before_database_access(monkeypatch):
    def forbidden(*a, **k):
        raise AssertionError("the database was touched")
    monkeypatch.setattr(txn, "Session", forbidden)
    for bad in ("SERIALIZABLE", "read committed", "READ UNCOMMITTED", "", None, 3):
        with pytest.raises(ContractError):
            with txn.short_txn(StubEngine(), isolation=bad):  # type: ignore[arg-type]
                pass


def test_only_the_three_read_methods_ask_for_repeatable_read():
    with open(repo.__file__, encoding="utf-8") as handle:
        source = handle.read()
    assert source.count('isolation="REPEATABLE READ"') == 3 and source.count("read_only=True") == 3
    for name in ("activate_authorization", "revoke_authorization"):
        assert "isolation" not in inspect.getsource(getattr(NetworkAuthorizationRepository, name))


# ---------- offline: a read-only recording session ----------

class ReadSession(FakeSession):
    """Answers reads, refuses any write or lock, and records the order and the transaction arguments."""
    def __init__(self, *a, top_epoch=None, clock=NOW, **k):
        super().__init__(*a, **k)
        self.txn_args, self.top_epoch, self.snapshot_hash, self.clock = None, top_epoch, None, clock

    def execute(self, stmt, *a, **k):
        sql_ = str(stmt)
        assert "FOR UPDATE" not in sql_ and stmt.__class__.__name__ not in ("Insert", "Update", "Delete"), sql_
        if "clock_timestamp" in sql_:
            self.events.append(("clock",))
            return FakeResult(scalar=self.clock)
        if "FROM provider_state" in sql_:
            self.events.append(("provider", a[0]["name"]))
            return FakeResult([] if self.missing_provider else [self.provider])
        raise AssertionError(sql_)

    def scalars(self, stmt):
        sql_ = str(stmt)
        if self.top_epoch is not None and "ORDER BY" in sql_ and "FROM network_authorization_event" not in sql_:
            self.events.append(("highest",))
            return Rows([SimpleNamespace(epoch=self.top_epoch)])
        if "FROM network_policy_snapshot" in sql_:
            self.snapshot_hash = stmt.compile().params["policy_hash_1"]
        return super().scalars(stmt)

    def add(self, obj):
        raise AssertionError("a read wrote")


def use_read(monkeypatch, session):
    @contextmanager
    def fake(engine, **kw):
        session.txn_args = kw
        yield session
    monkeypatch.setattr(repo, "short_txn", fake)
    return NetworkAuthorizationRepository(fake_pg_engine())


def status(monkeypatch, session, compiled=None, expected=EXPECTED, cap=CAP):
    return use_read(monkeypatch, session).read_authorization_status(cap, expected, compiled or policy(cap))


# ----- status: input validation, order, fact mapping -----

def test_invalid_status_inputs_are_refused_before_any_database_access(monkeypatch):
    def forbidden(*a, **k):
        raise AssertionError("the database was touched")
    monkeypatch.setattr(repo, "short_txn", forbidden)
    r = NetworkAuthorizationRepository(fake_pg_engine())
    other = policy(Capability.COINGECKO_REST_METADATA)
    for args in (("binance_rest_public", EXPECTED, policy()), (CAP, D1, policy()), (CAP, EXPECTED, "policy"),
                 (CAP, EXPECTED, other), (None, None, None)):
        with pytest.raises(ContractError):
            r.read_authorization_status(*args)  # type: ignore[arg-type]


def test_status_reads_in_one_read_only_repeatable_read_transaction_in_the_specified_order(monkeypatch):
    s = ReadSession(auths=[auth_row(1)])
    got = status(monkeypatch, s)
    assert s.txn_args == RR
    assert [e[0] for e in s.events] == ["clock", "provider", "highest", "event", "deployments", "snapshot"]
    assert ("provider", "binance_spot") in s.events
    assert got.verdict.code is StatusCode.EFFECTIVE and got.verdict.effective and got.verdict.record_exists
    assert got.verdict.restricted is False and got.verdict.deployment_current is True
    assert got.informational_only is True and got.observed_at == NOW and got.capability is CAP
    assert got.highest_authorization is not None and got.highest_authorization.epoch == 1
    assert got.highest_revocation is None and got.highest_deployment is not None
    assert got.highest_deployment.deployment_id == D1 and got.policy_hash == policy_hash(policy())
    assert got.restriction is RestrictionState.CLEAR


def test_status_without_an_authorization_reads_the_snapshot_of_the_compiled_policy(monkeypatch):
    s = ReadSession()
    got = status(monkeypatch, s)
    assert got.verdict.code is StatusCode.MISSING_AUTHORIZATION and not got.verdict.record_exists
    assert [e[0] for e in s.events] == ["clock", "provider", "highest", "deployments", "snapshot"]  # no event read
    assert s.snapshot_hash == policy_hash(policy()) and got.highest_authorization is None


def test_an_older_authorization_under_a_newer_compiled_policy_is_a_policy_mismatch_not_corrupt(monkeypatch):
    newer = policy(hosts=("b.example.test",))
    s = ReadSession(auths=[auth_row(1)])
    got = status(monkeypatch, s, compiled=newer)
    assert s.snapshot_hash == policy_hash(policy())  # the authorization's own policy was loaded
    assert got.verdict.code is StatusCode.POLICY_MISMATCH and got.verdict.record_exists and not got.verdict.effective
    assert got.policy_hash == policy_hash(newer)


def test_each_non_effective_cause_has_its_own_status(monkeypatch):
    bare = policy(budget_per_min=None)
    bare_snap = snap_row(policy_hash=policy_hash(bare), canonical_policy=policy_to_canonical(bare),
                         max_lifetime_s=bare.max_lifetime_s)
    cases = [
        (ReadSession(), {}, StatusCode.MISSING_AUTHORIZATION),
        (ReadSession(deps=[]), {}, StatusCode.MISSING_DEPLOYMENT),
        (ReadSession(snaps=[]), {}, StatusCode.MISSING_POLICY),
        (ReadSession(snaps=[bare_snap]), {"compiled": bare}, StatusCode.INCOMPLETE_POLICY),
        (ReadSession(auths=[auth_row(1)], deps=[dep_row(1, D1), dep_row(2, D2)]), {}, StatusCode.WRONG_DEPLOYMENT),
        (ReadSession(auths=[auth_row(1)], revocations=[event_row(1)]), {}, StatusCode.REVOKED),
        (ReadSession(auths=[auth_row(1)], provider=(True, None, None)), {}, StatusCode.ACTIVE_RESTRICTION),
    ]
    for session, kw, code in cases:
        got = status(monkeypatch, session, **kw)
        assert got.verdict.code is code and not got.verdict.effective, code
        assert session.inserted == [] and session.audits == []


def test_a_rotated_deployment_is_reported_as_not_current(monkeypatch):
    s = ReadSession(auths=[auth_row(1)], deps=[dep_row(1, D1), dep_row(2, D2)])
    got = status(monkeypatch, s, expected=DeploymentIdentity(D2))
    assert got.verdict.code is StatusCode.WRONG_DEPLOYMENT and got.verdict.deployment_current is False
    assert got.highest_deployment is not None and got.highest_deployment.generation == 2


def test_the_validity_window_boundaries(monkeypatch):
    def at(start):  # a one-hour authorization (the stored policy's maximum) starting at `start`
        return status(monkeypatch, ReadSession(auths=[auth_row(1, not_before=start, expires_at=start + HOUR)])
                      ).verdict.code
    second = timedelta(seconds=1)
    assert at(NOW) is StatusCode.EFFECTIVE  # valid from its first instant
    assert at(NOW - HOUR + second) is StatusCode.EFFECTIVE  # one second before it ends
    assert at(NOW - HOUR) is StatusCode.EXPIRED  # expired at its last instant
    assert at(NOW + second) is StatusCode.NOT_YET_VALID
    assert at(NOW - 2 * HOUR) is StatusCode.EXPIRED


def test_only_the_revocation_of_the_highest_epoch_counts_and_it_is_reported(monkeypatch):
    older = status(monkeypatch, ReadSession(auths=[auth_row(1), auth_row(2)], revocations=[event_row(1)]))
    assert older.verdict.code is StatusCode.EFFECTIVE and older.highest_revocation is None
    top = status(monkeypatch, ReadSession(auths=[auth_row(1), auth_row(2)], revocations=[event_row(2)]))
    assert top.verdict.code is StatusCode.REVOKED and top.highest_revocation is not None
    assert top.highest_revocation.epoch == 2 and top.highest_authorization.epoch == 2  # type: ignore[union-attr]


def test_each_restriction_kind_is_reported_and_an_expired_one_is_not(monkeypatch):
    for provider, kind, code in (((True, None, None), RestrictionState.MANUAL_BLOCK, StatusCode.ACTIVE_RESTRICTION),
                                 ((False, NOW + HOUR, None), RestrictionState.BAN, StatusCode.ACTIVE_RESTRICTION),
                                 ((False, None, NOW + HOUR), RestrictionState.COOLDOWN, StatusCode.ACTIVE_RESTRICTION),
                                 ((False, NOW - HOUR, NOW - HOUR), RestrictionState.CLEAR, StatusCode.EFFECTIVE)):
        got = status(monkeypatch, ReadSession(auths=[auth_row(1)], provider=provider))
        assert got.restriction is kind and got.verdict.code is code
        assert got.verdict.restricted is (kind is not RestrictionState.CLEAR)


def test_a_missing_or_malformed_provider_row_is_corrupt_never_effective(monkeypatch):
    for session in (ReadSession(auths=[auth_row(1)], missing_provider=True),
                    ReadSession(auths=[auth_row(1)], provider=("yes", None, None)),
                    ReadSession(auths=[auth_row(1)], provider=(False, datetime(2030, 1, 1), None))):
        got = status(monkeypatch, session)
        assert got.verdict.code is StatusCode.CORRUPT_HISTORY and not got.verdict.effective
        assert got.restriction is None


def test_malformed_stored_rows_give_a_corrupt_verdict_and_never_raise(monkeypatch):
    blank = SimpleNamespace(**{**vars(event_row(1)), "operator": " "})
    for session in (ReadSession(auths=[auth_row(1, lifetime_s=1)]),
                    ReadSession(auths=[auth_row(1, created_at=datetime(2030, 1, 1))]),
                    ReadSession(auths=[auth_row(1)], revocations=[blank]),
                    ReadSession(deps=[SimpleNamespace(**{**vars(dep_row()), "created_at": datetime(2030, 1, 1)})]),
                    ReadSession(snaps=[snap_row(canonical_policy=None)])):
        got = status(monkeypatch, session)
        assert got.verdict.code is StatusCode.CORRUPT_HISTORY and not got.verdict.effective


def test_an_unusable_database_clock_is_time_unavailable_never_a_local_clock(monkeypatch):
    got = status(monkeypatch, ReadSession(auths=[auth_row(1)], clock=None))
    assert got.verdict.code is StatusCode.TIME_UNAVAILABLE and not got.verdict.effective and got.observed_at is None
    naive = status(monkeypatch, ReadSession(auths=[auth_row(1)], clock=datetime(2030, 1, 1)))
    assert naive.verdict.code is StatusCode.TIME_UNAVAILABLE and naive.observed_at is None


def test_a_database_failure_is_an_error_never_a_missing_authorization(monkeypatch):
    for exc, expected in ((DatabaseUnavailable, DatabaseUnavailable), (LockTimeout, LockTimeout),
                          (StatementTimeout, StatementTimeout), (UnknownCommitOutcome, DatabaseUnavailable)):
        @contextmanager
        def fake(engine, _exc=exc, **kw):
            raise _exc()
            yield  # pragma: no cover
        monkeypatch.setattr(repo, "short_txn", fake)
        with pytest.raises(expected):
            NetworkAuthorizationRepository(fake_pg_engine()).read_authorization_status(CAP, EXPECTED, policy())


def test_a_programming_error_is_never_classified_as_a_database_failure(monkeypatch):
    @contextmanager
    def broken(engine, **kw):
        raise RuntimeError("a bug, not a database error")
        yield  # pragma: no cover
    monkeypatch.setattr(repo, "short_txn", broken)
    r = NetworkAuthorizationRepository(fake_pg_engine())
    for call in (lambda: r.read_authorization_status(CAP, EXPECTED, policy()), lambda: r.reconcile_activation(ref()),
                 lambda: r.reconcile_revocation(rev())):
        with pytest.raises(RuntimeError):
            call()

    class BadClock(ReadSession):
        def execute(self, stmt, *a, **k):
            if "clock_timestamp" in str(stmt):
                raise RuntimeError("a bug in the clock read")
            return super().execute(stmt, *a, **k)
    with pytest.raises(RuntimeError):
        status(monkeypatch, BadClock(auths=[auth_row(1)]))


# ----- reconciliation -----

def act(monkeypatch, session, r: ActivationRef | None = None):
    return use_read(monkeypatch, session).reconcile_activation(r or ref())


def revc(monkeypatch, session, r: RevocationRef | None = None):
    return use_read(monkeypatch, session).reconcile_revocation(r or rev())


def test_invalid_reconciliation_references_are_refused_before_any_database_access(monkeypatch):
    def forbidden(*a, **k):
        raise AssertionError("the database was touched")
    monkeypatch.setattr(repo, "short_txn", forbidden)
    r = NetworkAuthorizationRepository(fake_pg_engine())
    for bad in (rev(), "ref", None):
        with pytest.raises(ContractError):
            r.reconcile_activation(bad)  # type: ignore[arg-type]
    for bad in (ref(), "ref", None):
        with pytest.raises(ContractError):
            r.reconcile_revocation(bad)  # type: ignore[arg-type]


def test_activation_reconciliation_classifies_found_absent_and_conflict(monkeypatch):
    s = ReadSession(auths=[auth_row(1)])
    got = act(monkeypatch, s)
    assert s.txn_args == RR and [e[0] for e in s.events] == ["key", "highest", "event"]  # no lock, no clock
    assert (got.result.state, got.result.detail) == (Reconciled.FOUND, Detail.MATCH)
    assert got.is_highest is True and got.revoked is False
    absent = act(monkeypatch, ReadSession(auths=[auth_row(1)]), ref(epoch=2))
    assert (absent.result.state, absent.result.detail) == (Reconciled.NOT_FOUND, Detail.KEY_ABSENT)
    assert absent.is_highest is None and absent.revoked is None
    for other in (ref(reason="different"), ref(operator="carol"), ref(lifetime_s=1800)):
        conflict = act(monkeypatch, ReadSession(auths=[auth_row(1)]), other)
        assert (conflict.result.state, conflict.result.detail) == (Reconciled.INDETERMINATE, Detail.KEY_CONFLICT)
        assert conflict.is_highest is None and conflict.revoked is None  # never reported for a conflicting record


def test_a_historical_match_stays_found_after_rotation_and_reports_highest_and_revoked_separately(monkeypatch):
    s = ReadSession(auths=[auth_row(1), auth_row(2)], deps=[dep_row(1, D1), dep_row(2, D2)],
                    revocations=[event_row(1)])
    got = act(monkeypatch, s)
    assert got.result.state is Reconciled.FOUND and got.is_highest is False and got.revoked is True
    assert "deployments" not in [e[0] for e in s.events] and "snapshot" not in [e[0] for e in s.events]
    assert act(monkeypatch, ReadSession(auths=[auth_row(1), auth_row(2)]), ref(epoch=2)).revoked is False


def test_activation_reconciliation_never_reports_a_failure_as_absence(monkeypatch):
    for session in (ReadSession(auths=[auth_row(1, lifetime_s=1)]),
                    ReadSession(auths=[auth_row(1)], top_epoch=0),  # highest below the found epoch
                    ReadSession(auths=[], revocations=[event_row(1)]),  # a revocation without an authorization
                    ReadSession(auths=[auth_row(1)], revocations=[event_row(1, Capability.BINANCE_WS_NOTIFY)])):
        got = act(monkeypatch, session)
        assert (got.result.state, got.result.detail) == (Reconciled.INDETERMINATE, Detail.CORRUPT)
        assert got.is_highest is None and got.revoked is None


def test_a_failed_read_is_indeterminate_unavailable_in_both_reconciliations(monkeypatch):
    for exc in (DatabaseUnavailable, LockTimeout, StatementTimeout, UnknownCommitOutcome):
        @contextmanager
        def fake(engine, _exc=exc, **kw):
            raise _exc()
            yield  # pragma: no cover
        monkeypatch.setattr(repo, "short_txn", fake)
        r = NetworkAuthorizationRepository(fake_pg_engine())
        a, b = r.reconcile_activation(ref()), r.reconcile_revocation(rev())
        for got in (a, b):
            assert (got.result.state, got.result.detail) == (Reconciled.INDETERMINATE, Detail.UNAVAILABLE)
        assert (a.is_highest, a.revoked, b.epoch_is_highest, b.authorization_exists) == (None, None, None, None)

    @contextmanager
    def schema(engine, **kw):
        raise InternalSchemaMismatch()
        yield  # pragma: no cover
    monkeypatch.setattr(repo, "short_txn", schema)
    got = NetworkAuthorizationRepository(fake_pg_engine()).reconcile_activation(ref())
    assert (got.result.state, got.result.detail) == (Reconciled.INDETERMINATE, Detail.CORRUPT)


def test_revocation_reconciliation_classifies_and_reports_its_two_facts_separately(monkeypatch):
    s = ReadSession(auths=[auth_row(1)], revocations=[event_row(1)])
    got = revc(monkeypatch, s)
    assert s.txn_args == RR and [e[0] for e in s.events] == ["event", "key", "highest"]
    assert (got.result.state, got.result.detail) == (Reconciled.FOUND, Detail.MATCH)
    assert got.epoch_is_highest is True and got.authorization_exists is True
    older = revc(monkeypatch, ReadSession(auths=[auth_row(1), auth_row(2)], revocations=[event_row(1)]))
    assert older.result.state is Reconciled.FOUND and older.epoch_is_highest is False
    none_yet = revc(monkeypatch, ReadSession(auths=[auth_row(1)]))
    assert (none_yet.result.state, none_yet.result.detail) == (Reconciled.NOT_FOUND, Detail.KEY_ABSENT)
    assert none_yet.epoch_is_highest is True and none_yet.authorization_exists is True
    no_auth = revc(monkeypatch, ReadSession(), rev(epoch=5))
    assert no_auth.result.state is Reconciled.NOT_FOUND and no_auth.authorization_exists is False
    assert no_auth.epoch_is_highest is None


def test_a_conflicting_or_orphaned_revocation_event_is_never_found(monkeypatch):
    for other in (rev(reason="different"), rev(operator="carol")):
        got = revc(monkeypatch, ReadSession(auths=[auth_row(1)], revocations=[event_row(1)]), other)
        assert (got.result.state, got.result.detail) == (Reconciled.INDETERMINATE, Detail.KEY_CONFLICT)
        assert got.authorization_exists is True
    for session in (ReadSession(auths=[], revocations=[event_row(1)]),
                    ReadSession(auths=[auth_row(1, lifetime_s=1)]), ReadSession(auths=[auth_row(1)], top_epoch=0)):
        got = revc(monkeypatch, session)  # unreadable or contradictory: nothing further is claimed
        assert (got.result.state, got.result.detail) == (Reconciled.INDETERMINATE, Detail.CORRUPT)
        assert got.authorization_exists is None and got.epoch_is_highest is None
    other = revc(monkeypatch, ReadSession(auths=[auth_row(1)],
                                          revocations=[event_row(1, Capability.BINANCE_WS_NOTIFY)]))
    assert (other.result.state, other.result.detail) == (Reconciled.INDETERMINATE, Detail.CORRUPT)
    assert other.authorization_exists is True  # the read itself was fine; only the event is another key's


def test_each_capability_reads_its_own_provider_row_without_locking_it(monkeypatch):
    for cap in Capability:
        s = ReadSession(auths=[auth_row(1, cap)])
        status(monkeypatch, s, cap=cap)
        assert [e for e in s.events if e[0] == "provider"] == [("provider", STATE_OF[cap])]


def test_the_read_result_types_are_frozen_informational_and_carry_no_permission(monkeypatch):
    got = status(monkeypatch, ReadSession(auths=[auth_row(1)]))
    assert [f.name for f in dataclasses.fields(repo.AuthorizationStatus)] == [
        "capability", "observed_at", "highest_authorization", "highest_revocation", "highest_deployment",
        "policy_hash", "restriction", "verdict", "informational_only"]
    with pytest.raises(dataclasses.FrozenInstanceError):
        got.informational_only = False  # type: ignore[misc]
    assert [f.name for f in dataclasses.fields(repo.ActivationReconciliation)] == ["result", "is_highest", "revoked"]
    assert [f.name for f in dataclasses.fields(repo.RevocationReconciliation)] == [
        "result", "epoch_is_highest", "authorization_exists"]


# ---------- PostgreSQL (CI only) ----------

@pytest.fixture
def engine(postgres_db):
    e = create_engine(postgres_db)
    yield e
    e.dispose()  # before postgres_db downgrades the schema


TABLES = ("network_deployment", "network_policy_snapshot", "network_authorization", "network_authorization_event",
          "provider_state", "audit_log")
PRISTINE_VIOLATION = ("manual_block IS NOT FALSE OR ban_until IS NOT NULL OR cooldown_until IS NOT NULL "
                      "OR strikes <> 0 OR requested_wait_s IS NOT NULL OR in_flight_holder IS NOT NULL "
                      "OR in_flight_until IS NOT NULL OR in_flight_epoch <> 0")


def dump(engine):
    return {t: sql(engine, f"SELECT * FROM {t} ORDER BY 1, 2") for t in TABLES}  # noqa: S608  (fixed table names)


def repository(engine):
    return NetworkAuthorizationRepository(engine)


def pg_status(engine, cap: Capability = CAP, expected: str = D1, compiled=None):
    return repository(engine).read_authorization_status(cap, DeploymentIdentity(expected), compiled or policy(cap))


def test_pg_status_on_empty_and_partial_history_names_the_first_missing_thing_and_writes_nothing(engine):
    before = dump(engine)
    assert pg_status(engine).verdict.code is StatusCode.MISSING_POLICY
    NetworkPolicyRepository(engine).register_policy(PolicyRegisterRef.of(policy_to_canonical(policy())), "alice", "x")
    mid = dump(engine)
    got = pg_status(engine)
    assert got.verdict.code is StatusCode.MISSING_DEPLOYMENT and got.highest_authorization is None
    assert dump(engine) == mid and mid["network_authorization"] == before["network_authorization"] == []
    seed(engine)  # registers the same policy again (a no-op) and provisions the deployment
    got = pg_status(engine)
    assert got.verdict.code is StatusCode.MISSING_AUTHORIZATION and got.highest_deployment is not None


def test_pg_an_effective_status_reports_the_stored_facts_and_is_informational(engine):
    seed(engine)
    made = activate(engine, ref())
    got = pg_status(engine)
    assert got.verdict.code is StatusCode.EFFECTIVE and got.verdict.effective and got.informational_only is True
    assert got.highest_authorization == made.authorization and got.highest_revocation is None
    assert got.restriction is RestrictionState.CLEAR and got.verdict.restricted is False
    assert got.observed_at is not None and got.observed_at.utcoffset() == timedelta(0)
    assert got.highest_deployment is not None and got.highest_deployment.deployment_id == D1
    assert got.policy_hash == policy_hash(policy()) and got.verdict.deployment_current is True


def test_pg_expired_revoked_and_renewed_statuses(engine):
    seed(engine)
    activate(engine, ref(lifetime_s=1))
    sql(engine, "SELECT pg_sleep(1.3)")
    assert pg_status(engine).verdict.code is StatusCode.EXPIRED
    activate(engine, ref(epoch=2, reason="renew"))
    assert pg_status(engine).verdict.code is StatusCode.EFFECTIVE
    revoke_pg(engine, rev(epoch=2))
    got = pg_status(engine)
    assert got.verdict.code is StatusCode.REVOKED and got.highest_revocation is not None
    activate(engine, ref(epoch=3, reason="again"))
    got = pg_status(engine)
    assert got.verdict.code is StatusCode.EFFECTIVE and got.highest_revocation is None  # nothing was revived


def test_pg_a_rotation_makes_the_old_authorization_wrong_deployment(engine):
    seed(engine)
    activate(engine, ref())
    rotate(engine, D2)
    assert pg_status(engine, expected=D2).verdict.code is StatusCode.WRONG_DEPLOYMENT
    stale = pg_status(engine, expected=D1)  # a caller that still holds the old identity
    assert stale.verdict.code is StatusCode.WRONG_DEPLOYMENT and stale.verdict.deployment_current is False


def test_pg_an_older_authorization_under_a_newer_policy_is_a_policy_mismatch(engine):
    seed(engine)
    activate(engine, ref())
    newer = policy(hosts=("b.example.test",))
    NetworkPolicyRepository(engine).register_policy(PolicyRegisterRef.of(policy_to_canonical(newer)), "alice", "newer")
    got = pg_status(engine, compiled=newer)
    assert got.verdict.code is StatusCode.POLICY_MISMATCH and got.verdict.record_exists


def test_pg_every_restriction_kind_is_reported_and_the_provider_row_is_never_changed(engine):
    seed(engine)
    activate(engine, ref())
    steps = (("manual_block = true", RestrictionState.MANUAL_BLOCK),
             ("manual_block = false, ban_until = now() + interval '1 hour'", RestrictionState.BAN),
             ("ban_until = NULL, cooldown_until = now() + interval '1 hour'", RestrictionState.COOLDOWN))
    try:
        for assignment, kind in steps:
            sql(engine, f"UPDATE provider_state SET {assignment} WHERE provider = 'binance_spot'")  # noqa: S608
            before = provider_rows(engine)
            got = pg_status(engine)
            assert got.restriction is kind and got.verdict.code is StatusCode.ACTIVE_RESTRICTION
            assert provider_rows(engine) == before
    finally:  # the test's own restriction is removed here; a failure to do so propagates
        sql(engine, "UPDATE provider_state SET manual_block = false, ban_until = NULL, cooldown_until = NULL "
                    "WHERE provider = 'binance_spot'")
    assert sql(engine, f"SELECT provider FROM provider_state WHERE {PRISTINE_VIOLATION}") == []  # noqa: S608
    assert pg_status(engine).verdict.code is StatusCode.EFFECTIVE


def test_pg_a_missing_provider_row_is_corrupt_never_effective(engine):
    cap = Capability.COINGECKO_REST_METADATA
    seed(engine, cap)
    activate(engine, ref(cap))
    assert sql(engine, f"SELECT provider FROM provider_state WHERE {PRISTINE_VIOLATION}") == []  # noqa: S608
    sql(engine, "DELETE FROM provider_state WHERE provider = 'coingecko_rest_metadata'")
    try:
        got = pg_status(engine, cap)
        assert got.verdict.code is StatusCode.CORRUPT_HISTORY and not got.verdict.effective
    finally:  # restored pristine, as the migration inserts it; a failure to restore propagates
        sql(engine, "INSERT INTO provider_state (provider, updated_at) VALUES ('coingecko_rest_metadata', now())")
    assert sql(engine, f"SELECT provider FROM provider_state WHERE {PRISTINE_VIOLATION}") == []  # noqa: S608
    assert pg_status(engine, cap).verdict.code is StatusCode.EFFECTIVE


def test_pg_an_unreadable_stored_row_gives_a_corrupt_verdict(engine, monkeypatch):
    seed(engine)
    activate(engine, ref())

    def unreadable(row):
        raise repo.CorruptHistory()
    monkeypatch.setattr(repo, "_authorization", unreadable)  # the schema forbids storing a row that fails validation
    before = dump(engine)
    got = pg_status(engine)
    assert got.verdict.code is StatusCode.CORRUPT_HISTORY and not got.verdict.effective
    assert dump(engine) == before


def seen_statements(engine):
    statements: list[str] = []

    def record(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)
    event.listen(engine, "before_cursor_execute", record)
    return statements, lambda: event.remove(engine, "before_cursor_execute", record)


def test_pg_status_and_both_reconciliations_leave_the_database_byte_identical_and_issue_only_reads(engine):
    seed(engine)
    activate(engine, ref())
    activate(engine, ref(epoch=2, reason="renew"))
    revoke_pg(engine, rev(epoch=1))
    rotate(engine, D2)
    before = dump(engine)
    statements, stop = seen_statements(engine)
    try:
        r = repository(engine)
        assert r.read_authorization_status(CAP, DeploymentIdentity(D2), policy()).verdict.code is (
            StatusCode.WRONG_DEPLOYMENT)
        assert r.reconcile_activation(ref(epoch=1)).result.state is Reconciled.FOUND
        assert r.reconcile_revocation(rev(epoch=1)).result.state is Reconciled.FOUND
    finally:
        stop()
    assert dump(engine) == before
    assert statements and all(s.lstrip().upper().startswith(("SELECT", "BEGIN", "COMMIT", "ROLLBACK"))
                              for s in statements), statements
    assert not any("FOR UPDATE" in s.upper() or "INSERT" in s.upper() or "UPDATE " in s.upper() for s in statements
                   if "set_config" not in s)
    assert sum("transaction_read_only" in s for s in statements) == 3  # every read asked for a read-only transaction


def test_pg_a_read_only_repeatable_read_transaction_refuses_a_deliberate_write(engine):
    base = counts(engine)
    with pytest.raises(DatabaseUnavailable):
        with txn.short_txn(engine, **RR) as s:
            s.execute(text("INSERT INTO audit_log (at, actor, action, detail) VALUES (now(), 'x', 'y', '{}')"))
    assert counts(engine) == base


def pinned(monkeypatch, concurrent):
    """Every read-only transaction of the repository reads once (its snapshot is certainly taken), then another
    connection commits `concurrent()`, then the repository continues. Records the arguments it was opened with."""
    real, opened, inside = txn.short_txn, [], []

    @contextmanager
    def wrapper(engine_, **kw):
        if inside:  # a writer started by concurrent(): it must run on the real helper, never on this wrapper
            with real(engine_, **kw) as s:
                yield s
            return
        opened.append(kw)
        with real(engine_, **kw) as s:
            s.execute(text("SELECT count(*) FROM network_authorization")).scalar_one()
            inside.append(True)
            try:
                concurrent()
            finally:
                inside.clear()
            yield s
    monkeypatch.setattr(repo, "short_txn", wrapper)
    return opened


def test_the_pin_wraps_only_the_read_and_a_concurrent_writer_uses_the_real_helper(monkeypatch):
    calls, ran = [], []

    class Sess:
        def execute(self, *a, **k):
            return SimpleNamespace(scalar_one=lambda: 0)

    @contextmanager
    def real(engine_, **kw):
        calls.append(kw)
        yield Sess()
    monkeypatch.setattr(txn, "short_txn", real)

    def concurrent():
        ran.append(True)
        with repo.short_txn(None):  # what a writer does: with the old harness this re-entered the wrapper
            pass
    opened = pinned(monkeypatch, concurrent)
    with repo.short_txn(None, **RR):
        pass
    assert ran == [True] and opened == [RR] and calls == [RR, {}]


def test_pg_one_status_never_mixes_facts_from_before_and_after_a_concurrent_commit(engine, monkeypatch):
    seed(engine)
    activate(engine, ref())

    def concurrent():
        rotate(engine, D2)
        activate(engine, ref(epoch=2, deployment_id=D2, reason="after"), expected=D2)
    opened = pinned(monkeypatch, concurrent)
    got = pg_status(engine, expected=D1)
    assert opened == [RR]
    assert got.highest_authorization is not None and got.highest_authorization.epoch == 1  # not the new epoch 2
    assert got.highest_deployment is not None and got.highest_deployment.deployment_id == D1  # not the rotation
    assert got.verdict.code is StatusCode.EFFECTIVE  # old authorization with old deployment: one consistent picture
    monkeypatch.undo()
    fresh = pg_status(engine, expected=D2)
    assert fresh.highest_authorization is not None and fresh.highest_authorization.epoch == 2
    assert fresh.verdict.code is StatusCode.EFFECTIVE


def test_pg_a_reconciliation_reads_one_snapshot_even_when_the_key_is_committed_meanwhile(engine, monkeypatch):
    seed(engine)
    activate(engine, ref())
    opened = pinned(monkeypatch, lambda: activate(engine, ref(epoch=2, reason="late")))
    early = repository(engine).reconcile_activation(ref(epoch=2, reason="late"))
    assert opened == [RR] and early.result.state is Reconciled.NOT_FOUND  # committed after its snapshot: not seen
    monkeypatch.undo()
    later = repository(engine).reconcile_activation(ref(epoch=2, reason="late"))
    assert later.result.state is Reconciled.FOUND and later.is_highest is True and later.revoked is False


def test_pg_the_default_transaction_does_see_a_concurrent_commit_so_the_snapshot_test_is_meaningful(engine):
    seed(engine)
    activate(engine, ref())
    with txn.short_txn(engine) as s:
        first = s.execute(text("SELECT count(*) FROM network_authorization")).scalar_one()
        activate(engine, ref(epoch=2, reason="late"))
        second = s.execute(text("SELECT count(*) FROM network_authorization")).scalar_one()
    assert (first, second) == (1, 2)  # READ COMMITTED: each statement has its own snapshot
    with txn.short_txn(engine, **RR) as s:
        first = s.execute(text("SELECT count(*) FROM network_authorization")).scalar_one()
        activate(engine, ref(epoch=3, reason="later"))
        second = s.execute(text("SELECT count(*) FROM network_authorization")).scalar_one()
    assert (first, second) == (2, 2)  # REPEATABLE READ: one snapshot for the whole transaction


def test_pg_activation_reconciliation_follows_the_record_through_revocation_and_rotation(engine):
    seed(engine)
    r = repository(engine)
    absent = r.reconcile_activation(ref())
    assert (absent.result.state, absent.result.detail) == (Reconciled.NOT_FOUND, Detail.KEY_ABSENT)
    activate(engine, ref())
    found = r.reconcile_activation(ref())
    assert (found.result.state, found.result.detail) == (Reconciled.FOUND, Detail.MATCH)
    assert found.is_highest is True and found.revoked is False
    conflict = r.reconcile_activation(ref(reason="different"))
    assert (conflict.result.state, conflict.result.detail) == (Reconciled.INDETERMINATE, Detail.KEY_CONFLICT)
    activate(engine, ref(epoch=2, reason="renew"))
    revoke_pg(engine, rev(epoch=1))
    rotate(engine, D2)
    old = r.reconcile_activation(ref())  # after rotation the historical record is still FOUND
    assert old.result.state is Reconciled.FOUND and old.is_highest is False and old.revoked is True
    assert r.reconcile_activation(ref(epoch=2, reason="renew")).revoked is False
    after = dump(engine)
    r.reconcile_activation(ref())
    assert dump(engine) == after


def test_pg_revocation_reconciliation_reports_the_event_the_authorization_and_the_highest_epoch(engine):
    seed(engine)
    r = repository(engine)
    nothing = r.reconcile_revocation(rev())
    assert nothing.result.state is Reconciled.NOT_FOUND and nothing.authorization_exists is False
    activate(engine, ref())
    activate(engine, ref(epoch=2, reason="renew"))
    pending = r.reconcile_revocation(rev())
    assert pending.result.state is Reconciled.NOT_FOUND and pending.authorization_exists is True
    assert pending.epoch_is_highest is False
    revoke_pg(engine, rev())
    found = r.reconcile_revocation(rev())
    assert (found.result.state, found.result.detail) == (Reconciled.FOUND, Detail.MATCH)
    assert found.epoch_is_highest is False and found.authorization_exists is True
    for other in (rev(reason="different"), rev(operator="carol")):
        assert r.reconcile_revocation(other).result.detail is Detail.KEY_CONFLICT
    assert r.reconcile_revocation(rev(epoch=2)).epoch_is_highest is True


def test_pg_an_outage_is_a_database_error_for_status_and_indeterminate_for_reconciliation(postgres_db):
    bad = create_engine(make_url(postgres_db).set(port=1), connect_args={"connect_timeout": 2})
    try:
        r = repository(bad)
        with pytest.raises(DatabaseUnavailable):
            r.read_authorization_status(CAP, EXPECTED, policy())
        for got in (r.reconcile_activation(ref()), r.reconcile_revocation(rev())):
            assert (got.result.state, got.result.detail) == (Reconciled.INDETERMINATE, Detail.UNAVAILABLE)
    finally:
        bad.dispose()


def test_pg_a_fresh_repository_and_engine_give_the_same_answers(engine):
    seed(engine)
    activate(engine, ref())
    revoke_pg(engine, rev())
    first = (pg_status(engine), repository(engine).reconcile_activation(ref()),
             repository(engine).reconcile_revocation(rev()))
    fresh = create_engine(engine.url)
    try:
        again = (repository(fresh).read_authorization_status(CAP, EXPECTED, policy()),
                 repository(fresh).reconcile_activation(ref()), repository(fresh).reconcile_revocation(rev()))
    finally:
        fresh.dispose()
    assert again[0].verdict.code is StatusCode.REVOKED
    assert first[1:] == again[1:] and first[0].verdict == again[0].verdict


def test_pg_a_failed_commit_of_a_read_is_a_database_error_or_indeterminate_and_a_writer_stays_unknown(engine):
    seed(engine)
    activate(engine, ref())
    r = repository(engine)
    before = dump(engine)

    def boom(conn):
        raise OperationalError("COMMIT", {}, Driver(None, "connection lost"))
    event.listen(engine, "commit", boom)
    try:
        with pytest.raises(UnknownCommitOutcome):  # the helper itself is unchanged: a failed COMMIT is ambiguous
            with txn.short_txn(engine, **RR):
                pass
        with pytest.raises(DatabaseUnavailable):  # but nothing was written by a read: a plain database error
            r.read_authorization_status(CAP, EXPECTED, policy())
        for got in (r.reconcile_activation(ref()), r.reconcile_revocation(rev())):
            assert (got.result.state, got.result.detail) == (Reconciled.INDETERMINATE, Detail.UNAVAILABLE)
            assert got.result.state is not Reconciled.NOT_FOUND
        wanted = rev()
        with pytest.raises(UnknownCommitOutcome) as caught:  # a writer's failed COMMIT is still unknown, with its ref
            r.revoke_authorization(wanted, confirmation_phrase(wanted))
        assert caught.value.ref is wanted
    finally:
        event.remove(engine, "commit", boom)
    assert dump(engine) == before  # the injected failure happened before COMMIT reached the server
