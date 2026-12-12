"""Authorization activation writer (M2-C8e-4c). Part 1 is offline (a recording fake session, no connection).
Part 2 needs real PostgreSQL and is skipped locally without TEST_POSTGRES_URL (it runs in CI)."""
import dataclasses
import inspect
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, event, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError, OperationalError

from tests.test_network_authorization_contract import CAP, D1, D2, policy
from tests.test_network_deployment_concurrency import hold, run_together
from tests.test_network_policy_repository import Driver, fake_pg_engine
from tradeplat.market_data import _network_repository_txn as txn
from tradeplat.market_data import network_authorization_repository as repo
from tradeplat.market_data.network_authorization_contract import (
    ActivationRef,
    ActiveRestriction,
    CorruptHistory,
    DatabaseUnavailable,
    DeploymentRef,
    IncompletePolicy,
    InternalSchemaMismatch,
    LockTimeout,
    MissingAuthorization,
    MissingDeployment,
    MissingPolicy,
    OperationConflict,
    OperationKind,
    PolicyMismatch,
    PolicyRegisterRef,
    RevocationRef,
    UnknownCommitOutcome,
    UnsupportedBackend,
    WrongDeployment,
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
from tradeplat.market_data.network_deployment_repository import NetworkDeploymentRepository
from tradeplat.market_data.network_policy_repository import NetworkPolicyRepository

SOURCE = Path(repo.__file__)
NOW = datetime(2030, 1, 1, 12, 0, 0, 123456, tzinfo=UTC)
EXPECTED = DeploymentIdentity(D1)
STATE_OF = {Capability.BINANCE_REST_PUBLIC: "binance_spot", Capability.COINGECKO_REST_METADATA:
            "coingecko_rest_metadata", Capability.BINANCE_WS_NOTIFY: "binance_ws_notify"}
HOUR = timedelta(hours=1)


def ref(cap: Capability = CAP, epoch: int = 1, **over: object) -> ActivationRef:
    base: dict[str, object] = dict(capability=cap, expected_epoch=epoch, policy_hash=policy_hash(policy(cap)),
                                   deployment_id=D1, lifetime_s=3600, operator="alice", reason="go")
    base.update(over)
    return ActivationRef(**base)  # type: ignore[arg-type]


def phrase(r: ActivationRef) -> str:
    return confirmation_phrase(r)


# ---------- offline: a recording fake session ----------

def auth_row(epoch: int = 1, cap: Capability = CAP, **over: object):
    start = NOW - timedelta(minutes=1)
    base: dict[str, object] = dict(capability=cap.value, epoch=epoch, policy_hash=policy_hash(policy(cap)),
                                   deployment_id=D1, not_before=start, expires_at=start + HOUR, lifetime_s=3600,
                                   operator="alice", reason="go", created_at=start)
    base.update(over)
    return SimpleNamespace(**base)


def dep_row(gen: int = 1, dep: str = D1):
    return SimpleNamespace(generation=gen, deployment_id=dep, provisioned_by="alice", reason="first", created_at=NOW)


def snap_row(cap: Capability = CAP, **over: object):
    p = policy(cap)
    base: dict[str, object] = dict(policy_hash=policy_hash(p), capability=cap.value,
                                   canonical_policy=policy_to_canonical(p), max_lifetime_s=p.max_lifetime_s,
                                   created_at=NOW)
    base.update(over)
    return SimpleNamespace(**base)


def event_row(epoch: int = 1, cap: Capability = CAP):
    return SimpleNamespace(capability=cap.value, epoch=epoch, action="REVOKE", operator="bob", reason="stop",
                           created_at=NOW)


class Rows(list):
    def first(self):
        return self[0] if self else None


class FakeResult:
    def __init__(self, items=(), scalar=None):
        self.items, self.scalar = list(items), scalar

    def first(self):
        return self.items[0] if self.items else None

    def scalar_one(self):
        return self.scalar


class FakeSession:
    """Answers what the writer asks and records the ORDER of everything it was asked."""
    def __init__(self, auths=(), deps=None, snaps=None, revocations=(), provider=(False, None, None),
                 missing_provider=False):
        self.auths = list(auths)
        self.deps = [dep_row()] if deps is None else list(deps)
        self.snaps = [snap_row()] if snaps is None else list(snaps)
        self.revocations, self.provider, self.missing_provider = list(revocations), provider, missing_provider
        self.events, self.audits, self.inserted = [], [], []

    def execute(self, stmt, *a, **k):
        sql = str(stmt)
        if "FOR UPDATE" in sql:
            self.events.append(("lock", a[0]["name"]))
            return FakeResult([] if self.missing_provider else [self.provider])
        if stmt.__class__.__name__ == "Insert":
            self.events.append(("insert",))
            self.inserted.append(stmt.compile().params)
            return FakeResult()
        if "clock_timestamp" in sql:
            self.events.append(("clock",))
            return FakeResult(scalar=NOW)
        raise AssertionError(sql)

    def scalars(self, stmt):
        sql, params = str(stmt), stmt.compile().params
        if "FROM network_authorization_event" in sql:
            self.events.append(("event",))
            return Rows(r for r in self.revocations if r.epoch == params["epoch_1"])
        if "FROM network_authorization" in sql:
            if "ORDER BY" in sql:
                self.events.append(("highest",))
                return Rows(sorted(self.auths, key=lambda r: -r.epoch)[:1])
            self.events.append(("key",))
            return Rows(r for r in self.auths if r.epoch == params["epoch_1"])
        if "FROM network_deployment" in sql:
            self.events.append(("deployments",))
            return Rows(sorted(self.deps, key=lambda r: r.generation))
        if "FROM network_policy_snapshot" in sql:
            self.events.append(("snapshot",))
            return Rows(r for r in self.snaps if r.policy_hash == params["policy_hash_1"])
        raise AssertionError(sql)

    def add(self, obj):
        self.events.append(("audit",))
        self.audits.append(obj)


def use(monkeypatch, session):
    @contextmanager
    def fake(engine, *, read_only=False):
        yield session
    monkeypatch.setattr(repo, "short_txn", fake)
    monkeypatch.setattr(repo, "db_now", lambda s: (s.events.append(("clock",)), NOW)[1])
    return NetworkAuthorizationRepository(fake_pg_engine())


def go(monkeypatch, session, r: ActivationRef | None = None, expected=EXPECTED, compiled=None):
    r = r or ref()
    return use(monkeypatch, session).activate_authorization(r, phrase(r), expected, compiled or policy(r.capability))


# ----- construction and validation (no database access) -----

def test_only_postgresql_engines_are_accepted():
    for bad in (create_engine("sqlite://"), None, "postgresql://x", object()):
        with pytest.raises(UnsupportedBackend):
            NetworkAuthorizationRepository(bad)  # type: ignore[arg-type]
    assert NetworkAuthorizationRepository(fake_pg_engine())


def test_invalid_commands_are_refused_before_any_database_access(monkeypatch):
    def forbidden(*a, **k):
        raise AssertionError("the database was touched")
    monkeypatch.setattr(repo, "short_txn", forbidden)
    r = NetworkAuthorizationRepository(fake_pg_engine())
    good, ok = ref(), phrase(ref())
    other = policy(hosts=("b.example.test",))
    bare = policy(budget_per_min=None)
    cases = [
        (ContractError, good, "", EXPECTED, policy()), (ContractError, good, ok.lower(), EXPECTED, policy()),
        (ContractError, good, ok + " ", EXPECTED, policy()), (ContractError, good, None, EXPECTED, policy()),
        (ContractError, good, phrase(ref(epoch=2)), EXPECTED, policy()),  # a phrase for another epoch
        (ContractError, "ref", ok, EXPECTED, policy()), (ContractError, good, ok, D1, policy()),
        (ContractError, good, ok, EXPECTED, "policy"),
        (PolicyMismatch, good, ok, EXPECTED, policy(Capability.COINGECKO_REST_METADATA)),
        (PolicyMismatch, good, ok, EXPECTED, other), (IncompletePolicy, good, ok, EXPECTED, bare),
        (WrongDeployment, good, ok, DeploymentIdentity(D2), policy()),
    ]
    for error, a, b, c, d in cases:
        with pytest.raises(error):
            r.activate_authorization(a, b, c, d)  # type: ignore[arg-type]


# ----- locking, clock and read order -----

def test_a_first_activation_locks_then_reads_the_clock_then_reads_every_fact_then_writes(monkeypatch):
    s = FakeSession()
    got = go(monkeypatch, s)
    assert [e[0] for e in s.events] == ["lock", "clock", "key", "highest", "deployments", "snapshot", "insert", "audit"]
    assert got.created and got.is_highest and got.revoked is False and got.deployment_current
    assert not got.restricted_now


@pytest.mark.parametrize("cap", list(Capability))
def test_only_the_mapped_provider_row_is_locked(monkeypatch, cap):
    s = FakeSession(snaps=[snap_row(cap)])
    go(monkeypatch, s, ref(cap))
    assert [e for e in s.events if e[0] == "lock"] == [("lock", STATE_OF[cap])]
    assert dict(repo.state_key.__globals__["CAPABILITY_STATE_KEY"]) == {c: STATE_OF[c] for c in Capability}


def test_the_next_epoch_reads_the_revocation_of_the_highest_row(monkeypatch):
    s = FakeSession(auths=[auth_row(1)], revocations=[event_row(1)])
    got = go(monkeypatch, s, ref(epoch=2))
    assert got.created and got.authorization.epoch == 2
    assert [e[0] for e in s.events] == ["lock", "clock", "key", "highest", "event", "deployments", "snapshot",
                                        "insert", "audit"]


def test_a_missing_or_unreadable_provider_row_refuses_and_reads_nothing_further(monkeypatch):
    s = FakeSession(missing_provider=True)
    with pytest.raises(InternalSchemaMismatch):
        go(monkeypatch, s)
    assert [e[0] for e in s.events] == ["lock"] and s.inserted == [] and s.audits == []
    for bad in ((None, None, None), (False, datetime(2030, 1, 1), None), (False, None, "tomorrow"), ("no", None, None)):
        s = FakeSession(provider=bad)
        with pytest.raises(InternalSchemaMismatch):
            go(monkeypatch, s)
        assert s.inserted == [] and ("key",) not in s.events


# ----- the new record -----

def test_the_insert_uses_the_database_instant_and_one_audit_row(monkeypatch):
    s = FakeSession()
    r = ref(lifetime_s=1800, reason="because")
    got = go(monkeypatch, s, r)
    (values,) = s.inserted
    assert values["not_before"] == NOW and values["created_at"] == NOW
    assert values["expires_at"] == NOW + timedelta(seconds=1800) and values["lifetime_s"] == 1800
    assert (values["capability"], values["epoch"], values["policy_hash"], values["deployment_id"]) == (
        CAP.value, 1, r.policy_hash, D1)
    assert (values["operator"], values["reason"]) == ("alice", "because")
    (audit,) = s.audits
    assert (audit.actor, audit.action, audit.at) == ("alice", "network_authorization_activated", NOW)
    assert audit.detail == {"capability": CAP.value, "epoch": 1, "policy_hash": r.policy_hash, "deployment_id": D1,
                            "lifetime_s": 1800, "reason": "because"}
    assert "canonical" not in str(audit.detail).lower()
    assert got.authorization.created_at == NOW and got.authorization.not_before == NOW
    assert got.authorization.expires_at - got.authorization.not_before == timedelta(seconds=1800)


def test_a_second_activation_is_epoch_two_and_never_falls_back(monkeypatch):
    s = FakeSession(auths=[auth_row(1)])
    assert go(monkeypatch, s, ref(epoch=2)).authorization.epoch == 2
    expired = auth_row(1, not_before=NOW - 2 * HOUR, expires_at=NOW - HOUR, created_at=NOW - 2 * HOUR)
    assert go(monkeypatch, FakeSession(auths=[expired], revocations=[event_row(1)]), ref(epoch=2)).created


@pytest.mark.parametrize("epoch, highest", [(1, 1), (3, 1), (2, 2), (5, None), (2, None)])
def test_stale_or_gapped_epochs_conflict_and_write_nothing(monkeypatch, epoch, highest):
    s = FakeSession(auths=[] if highest is None else [auth_row(highest)])
    with pytest.raises(OperationConflict):
        go(monkeypatch, s, ref(epoch=epoch, reason="different"))
    assert s.inserted == [] and s.audits == []


def test_missing_or_wrong_facts_refuse_and_write_nothing(monkeypatch):
    for session, error in ((FakeSession(deps=[]), MissingDeployment),
                           (FakeSession(deps=[dep_row(1, D1), dep_row(2, D2)]), WrongDeployment),
                           (FakeSession(snaps=[]), MissingPolicy),
                           (FakeSession(snaps=[snap_row(max_lifetime_s=60)]), CorruptHistory),
                           (FakeSession(auths=[auth_row(1, capability=Capability.BINANCE_WS_NOTIFY.value)]),
                            CorruptHistory)):
        with pytest.raises(error):
            go(monkeypatch, session, ref(epoch=2) if session.auths else None)
        assert session.inserted == [] and session.audits == []


def test_a_lifetime_above_the_stored_maximum_conflicts(monkeypatch):
    s = FakeSession()
    with pytest.raises(OperationConflict):
        go(monkeypatch, s, ref(lifetime_s=3601))
    assert s.inserted == []


# ----- restrictions -----

def test_manual_block_refuses_a_new_activation_but_not_the_identification_of_an_existing_one(monkeypatch):
    blocked = (True, None, None)
    s = FakeSession(provider=blocked)
    with pytest.raises(ActiveRestriction):
        go(monkeypatch, s)
    assert s.inserted == [] and s.audits == []
    existing = FakeSession(auths=[auth_row(1)], provider=blocked)
    got = go(monkeypatch, existing)
    assert not got.created and existing.inserted == [] and existing.audits == []


@pytest.mark.parametrize("provider, restricted", [
    ((False, NOW + HOUR, None), True), ((False, None, NOW + HOUR), True), ((False, NOW - HOUR, NOW - HOUR), False),
    ((False, NOW, NOW), False), ((False, None, None), False)])
def test_ban_and_cooldown_inform_and_never_refuse(monkeypatch, provider, restricted):
    s = FakeSession(provider=provider)
    got = go(monkeypatch, s)
    assert got.created and got.restricted_now is restricted and len(s.audits) == 1


# ----- key first -----

def test_an_identical_repeat_returns_the_stored_row_and_writes_nothing(monkeypatch):
    row = auth_row(1)
    s = FakeSession(auths=[row])
    got = go(monkeypatch, s)
    assert not got.created and got.is_highest and got.revoked is False and got.deployment_current
    assert got.authorization.created_at == row.created_at and got.authorization.not_before == row.not_before
    assert s.inserted == [] and s.audits == []


@pytest.mark.parametrize("over", [dict(policy_hash="1" * 64), dict(deployment_id=D2), dict(operator="carol"),
                                  dict(reason="other")])
def test_the_same_key_with_other_content_conflicts(monkeypatch, over):
    s = FakeSession(auths=[auth_row(1, **over)])
    with pytest.raises(OperationConflict):
        go(monkeypatch, s)
    assert s.inserted == [] and s.audits == []


def test_a_matching_record_after_rotation_is_identified_but_not_current_and_not_revived(monkeypatch):
    s = FakeSession(auths=[auth_row(1)], deps=[dep_row(1, D1), dep_row(2, D2)])
    got = go(monkeypatch, s)  # the caller still holds the old identity
    assert not got.created and got.deployment_current is False and s.inserted == [] and s.audits == []
    with pytest.raises(WrongDeployment):
        go(monkeypatch, FakeSession(auths=[auth_row(1)], deps=[dep_row(1, D1), dep_row(2, D2)]), ref(epoch=2))


def test_a_revoked_or_superseded_match_is_reported_not_hidden(monkeypatch):
    revoked = go(monkeypatch, FakeSession(auths=[auth_row(1)], revocations=[event_row(1)]))
    assert not revoked.created and revoked.revoked is True
    old = go(monkeypatch, FakeSession(auths=[auth_row(1), auth_row(2)]))
    assert not old.created and old.is_highest is False and old.revoked is None


def test_malformed_stored_rows_are_corrupt_never_converted(monkeypatch):
    for bad in (auth_row(1, created_at=datetime(2030, 1, 1)), auth_row(1, lifetime_s=1), auth_row(0),
                auth_row(1, operator="  ")):
        with pytest.raises(CorruptHistory):
            go(monkeypatch, FakeSession(auths=[bad]))
    with pytest.raises(CorruptHistory):
        go(monkeypatch, FakeSession(deps=[SimpleNamespace(**{**vars(dep_row()), "created_at": datetime(2030, 1, 1)})]))
    with pytest.raises(CorruptHistory):
        go(monkeypatch, FakeSession(snaps=[snap_row(canonical_policy=None)]))


def test_stored_policy_bytes_may_arrive_as_a_memoryview(monkeypatch):
    s = FakeSession(snaps=[snap_row(canonical_policy=memoryview(policy_to_canonical(policy())))])
    assert go(monkeypatch, s).created


def test_an_unknown_commit_carries_the_reference_and_is_not_retried(monkeypatch):
    calls = []

    @contextmanager
    def fake(engine, *, read_only=False):
        calls.append(1)
        raise UnknownCommitOutcome()
        yield  # pragma: no cover
    monkeypatch.setattr(repo, "short_txn", fake)
    r = ref()
    with pytest.raises(UnknownCommitOutcome) as caught:
        NetworkAuthorizationRepository(fake_pg_engine()).activate_authorization(r, phrase(r), EXPECTED, policy())
    assert caught.value.ref is r and calls == [1]


# ----- revocation (M2-C8e-4d-B) -----

def rev(cap: Capability = CAP, epoch: int = 1, **over: object) -> RevocationRef:
    base: dict[str, object] = dict(capability=cap, epoch=epoch, operator="bob", reason="stop")
    base.update(over)
    return RevocationRef(**base)  # type: ignore[arg-type]


def revoke(monkeypatch, session, r: RevocationRef | None = None):
    r = r or rev()
    return use(monkeypatch, session).revoke_authorization(r, confirmation_phrase(r))


def test_an_invalid_revocation_is_refused_before_any_database_access(monkeypatch):
    def forbidden(*a, **k):
        raise AssertionError("the database was touched")
    monkeypatch.setattr(repo, "short_txn", forbidden)
    r = NetworkAuthorizationRepository(fake_pg_engine())
    good = rev()
    ok = confirmation_phrase(good)
    assert ok == f"REVOKE {CAP.value} EPOCH 1"
    for ref_, confirm in ((ref(), phrase(ref())), ("ref", ok), (None, ok), (good, ""), (good, ok.lower()),
                          (good, ok + " "), (good, None), (good, phrase(ref())),
                          (good, confirmation_phrase(rev(epoch=2))),
                          (good, confirmation_phrase(rev(Capability.BINANCE_WS_NOTIFY)))):
        with pytest.raises(ContractError):
            r.revoke_authorization(ref_, confirm)  # type: ignore[arg-type]


def test_a_new_revocation_locks_then_reads_the_clock_then_reads_then_writes_and_needs_no_policy_or_deployment(
        monkeypatch):
    s = FakeSession(auths=[auth_row(1)], deps=[], snaps=[])  # no deployment and no policy snapshot exist
    got = revoke(monkeypatch, s)
    assert [e[0] for e in s.events] == ["lock", "clock", "key", "highest", "event", "insert", "audit"]
    assert got.created and got.epoch_is_highest and not got.superseded
    assert got.authorization.epoch == 1 and got.authorization.deployment_id == D1
    assert (got.revocation.capability, got.revocation.epoch, got.revocation.operator, got.revocation.reason,
            got.revocation.created_at) == (CAP.value, 1, "bob", "stop", NOW)


def test_the_new_event_and_the_audit_row_have_exactly_the_specified_shape(monkeypatch):
    s = FakeSession(auths=[auth_row(1)])
    revoke(monkeypatch, s)
    (params,) = s.inserted
    assert params == dict(capability=CAP.value, epoch=1, action="REVOKE", operator="bob", reason="stop",
                          created_at=NOW)
    (audit,) = s.audits
    assert (audit.at, audit.actor, audit.action) == (NOW, "bob", "network_authorization_revoked")
    assert audit.detail == {"capability": CAP.value, "epoch": 1, "reason": "stop"}


def test_an_identical_repeat_identifies_the_event_and_writes_nothing(monkeypatch):
    s = FakeSession(auths=[auth_row(1)], revocations=[event_row(1)])
    got = revoke(monkeypatch, s)
    assert not got.created and got.revocation.operator == "bob" and got.revocation.reason == "stop"
    assert [e[0] for e in s.events] == ["lock", "clock", "key", "highest", "event"]
    assert s.inserted == [] and s.audits == []


def test_a_conflicting_repeat_is_refused_and_writes_nothing(monkeypatch):
    for other in (rev(reason="different"), rev(operator="carol")):
        s = FakeSession(auths=[auth_row(1)], revocations=[event_row(1)])
        with pytest.raises(OperationConflict):
            revoke(monkeypatch, s, other)
        assert s.inserted == [] and s.audits == []


def test_a_missing_authorization_is_refused_and_writes_nothing(monkeypatch):
    for session, r in ((FakeSession(), rev()), (FakeSession(auths=[auth_row(1)]), rev(epoch=2))):
        with pytest.raises(MissingAuthorization):
            revoke(monkeypatch, session, r)
        assert session.inserted == [] and session.audits == []


def test_an_older_epoch_is_revoked_as_superseded_and_the_newer_one_is_untouched(monkeypatch):
    s = FakeSession(auths=[auth_row(1), auth_row(2)])
    got = revoke(monkeypatch, s)
    assert got.created and got.superseded and not got.epoch_is_highest and got.authorization.epoch == 1
    assert [p["epoch"] for p in s.inserted] == [1]  # only the named epoch: no fallback, no renewal


def test_an_expired_epoch_can_be_revoked(monkeypatch):
    gone = auth_row(1, not_before=NOW - 3 * HOUR, expires_at=NOW - 2 * HOUR, created_at=NOW - 3 * HOUR)
    got = revoke(monkeypatch, FakeSession(auths=[gone]))
    assert got.created and got.authorization.expires_at < NOW


def test_a_restriction_never_stops_a_revocation_and_the_provider_row_is_never_read(monkeypatch):
    soon = NOW + HOUR
    for provider in ((True, None, None), (False, soon, None), (False, None, soon), ("yes", "garbage", object()),
                     (None, None, None)):
        s = FakeSession(auths=[auth_row(1)], provider=provider)
        assert revoke(monkeypatch, s).created and len(s.inserted) == 1


def test_each_capability_locks_its_own_single_provider_row(monkeypatch):
    for cap in Capability:
        s = FakeSession(auths=[auth_row(1, cap)])
        revoke(monkeypatch, s, rev(cap))
        assert [e for e in s.events if e[0] == "lock"] == [("lock", STATE_OF[cap])]
        assert s.inserted[0]["capability"] == cap.value


def test_a_missing_provider_row_refuses_before_anything_else(monkeypatch):
    s = FakeSession(auths=[auth_row(1)], missing_provider=True)
    with pytest.raises(InternalSchemaMismatch):
        revoke(monkeypatch, s)
    assert s.events == [("lock", "binance_spot")] and s.inserted == [] and s.audits == []


def test_contradictory_stored_rows_are_corrupt_and_nothing_is_written(monkeypatch):
    other = event_row(1, Capability.BINANCE_WS_NOTIFY)  # an event of another capability under this key
    for session in (FakeSession(auths=[auth_row(1, lifetime_s=1)]), FakeSession(auths=[auth_row(1)],
                    revocations=[other]), FakeSession(auths=[auth_row(1, created_at=datetime(2030, 1, 1))])):
        with pytest.raises(CorruptHistory):
            revoke(monkeypatch, session)
        assert session.inserted == [] and session.audits == []


def test_a_revocation_unknown_commit_carries_the_exact_reference_and_is_not_retried(monkeypatch):
    calls = []

    @contextmanager
    def fake(engine, *, read_only=False):
        calls.append(1)
        raise UnknownCommitOutcome()
        yield  # pragma: no cover
    monkeypatch.setattr(repo, "short_txn", fake)
    r = rev()
    with pytest.raises(UnknownCommitOutcome) as caught:
        NetworkAuthorizationRepository(fake_pg_engine()).revoke_authorization(r, confirmation_phrase(r))
    assert caught.value.ref is r and calls == [1]


# ----- source safety -----

def test_the_module_has_no_network_gate_clock_or_session_surface():
    text_ = SOURCE.read_text(encoding="utf-8").lower()
    for needle in ("httpx", "socket", "requests", "urllib", "os.environ", "getenv", "provider_gate",
                   "provider_clearance", "allowed_providers", "uuid4", "import uuid", "random", "transport", "trading",
                   "while ", "sleep", "datetime.now", "utcnow", "update(", "delete(", "providerstaterow"):
        assert needle not in text_, needle
    public = {n for n in dir(NetworkAuthorizationRepository) if not n.startswith("_")}
    assert public == {"activate_authorization", "revoke_authorization", "read_authorization_status",
                      "reconcile_activation", "reconcile_revocation"}
    for name in public:
        sig = str(inspect.signature(getattr(NetworkAuthorizationRepository, name)))
        assert "Session" not in sig and "Connection" not in sig and "Callable" not in sig
    assert not hasattr(NetworkAuthorizationRepository(fake_pg_engine()), "engine")
    for result in (repo.ActivationResult, repo.RevocationResult, repo.AuthorizationStatus,
                   repo.ActivationReconciliation, repo.RevocationReconciliation):
        assert dataclasses.is_dataclass(result) and result.__dataclass_params__.frozen  # type: ignore[attr-defined]
        names = {f.name for f in dataclasses.fields(result)}
        assert not {n for n in names if any(w in n for w in ("token", "allow", "permit", "transport", "gate", "grant"))}
    assert [f.name for f in dataclasses.fields(repo.RevocationResult)] == [
        "authorization", "revocation", "created", "epoch_is_highest", "superseded"]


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


def seed(engine, cap: Capability = CAP, identity: str = D1):
    """A registered policy snapshot and a provisioned deployment: the prerequisites of an activation."""
    NetworkPolicyRepository(engine).register_policy(PolicyRegisterRef.of(policy_to_canonical(policy(cap))), "alice",
                                                    "seed")
    ref_d = DeploymentRef(OperationKind.DEPLOYMENT_PROVISION, identity, "alice", "first")
    NetworkDeploymentRepository(engine).provision_deployment(ref_d, confirmation_phrase(ref_d))


def activate(engine, r: ActivationRef, expected: str = D1):
    return NetworkAuthorizationRepository(engine).activate_authorization(
        r, phrase(r), DeploymentIdentity(expected), policy(r.capability))


def rotate(engine, identity: str):
    ref_r = DeploymentRef(OperationKind.DEPLOYMENT_ROTATE, identity, "alice", "next")
    return NetworkDeploymentRepository(engine).rotate_deployment(ref_r, confirmation_phrase(ref_r))


def auth_rows(engine):
    return sql(engine, "SELECT capability, epoch, policy_hash, deployment_id, not_before, expires_at, lifetime_s, "
                       "operator, reason, created_at FROM network_authorization ORDER BY capability, epoch")


def test_pg_first_activation_stores_one_row_and_one_audit_entry_and_touches_no_provider_state(engine):
    seed(engine)
    before, base = provider_rows(engine), counts(engine)
    got = activate(engine, ref())
    assert got.created and got.is_highest and got.revoked is False and got.deployment_current
    (row,) = auth_rows(engine)
    cap, epoch, h, dep, not_before, expires_at, life, who, why, created_at = row
    assert (cap, epoch, h, dep, life, who, why) == (CAP.value, 1, ref().policy_hash, D1, 3600, "alice", "go")
    assert not_before == created_at == got.authorization.not_before and not_before.utcoffset() == timedelta(0)
    assert expires_at - not_before == timedelta(seconds=3600) and expires_at == got.authorization.expires_at
    audit_sql = "SELECT actor, action, detail FROM audit_log WHERE action = 'network_authorization_activated'"
    assert sql(engine, audit_sql) == [
        ("alice", "network_authorization_activated",
         {"capability": CAP.value, "epoch": 1, "policy_hash": ref().policy_hash, "deployment_id": D1,
          "lifetime_s": 3600, "reason": "go"})]
    after = counts(engine)
    assert after["network_authorization"] == 1 and after["audit_log"] == base["audit_log"] + 1
    assert after["network_authorization_event"] == 0 and provider_rows(engine) == before


def test_pg_a_second_activation_is_a_renewal_with_a_new_epoch(engine):
    seed(engine)
    first = activate(engine, ref())
    second = activate(engine, ref(epoch=2, reason="renew"))
    assert second.created and second.authorization.epoch == 2
    rows = auth_rows(engine)
    assert [r[1] for r in rows] == [1, 2] and rows[0][9] == first.authorization.created_at
    assert rows[1][5] - rows[1][4] == timedelta(seconds=3600)


def test_pg_an_identical_repeat_after_a_restart_adds_nothing_and_a_conflicting_one_is_refused(engine):
    seed(engine)
    first = activate(engine, ref())
    before = counts(engine)
    again = activate(engine, ref())
    assert not again.created and again.authorization == first.authorization and counts(engine) == before
    for other in (ref(reason="different"), ref(operator="carol"), ref(lifetime_s=1800)):
        with pytest.raises(OperationConflict):
            activate(engine, other)
    assert counts(engine) == before


def test_pg_stale_and_gapped_epochs_conflict(engine):
    seed(engine)
    activate(engine, ref())
    for epoch in (1, 3):
        with pytest.raises(OperationConflict):
            activate(engine, ref(epoch=epoch, reason="other"))
    assert counts(engine)["network_authorization"] == 1


def test_pg_a_manual_block_refuses_a_new_activation_and_is_never_cleared(engine):
    seed(engine)
    sql(engine, "UPDATE provider_state SET manual_block = true WHERE provider = 'binance_spot'")
    before, base = provider_rows(engine), counts(engine)
    with pytest.raises(ActiveRestriction):
        activate(engine, ref())
    assert counts(engine) == base and provider_rows(engine) == before


def test_pg_a_ban_or_cooldown_permits_activation_reports_it_and_stays_untouched(engine):
    seed(engine)
    sql(engine, "UPDATE provider_state SET ban_until = now() + interval '1 hour' WHERE provider = 'binance_spot'")
    before = provider_rows(engine)
    got = activate(engine, ref())
    assert got.created and got.restricted_now and provider_rows(engine) == before
    sql(engine, "UPDATE provider_state SET ban_until = NULL, cooldown_until = now() + interval '1 hour' "
                "WHERE provider = 'binance_spot'")
    before = provider_rows(engine)
    assert activate(engine, ref(epoch=2)).restricted_now and provider_rows(engine) == before
    sql(engine, "UPDATE provider_state SET cooldown_until = now() - interval '1 hour' WHERE provider = 'binance_spot'")
    assert not activate(engine, ref(epoch=3)).restricted_now  # an expired cooldown is no restriction


def test_pg_a_manual_block_still_lets_an_existing_record_be_identified(engine):
    seed(engine)
    activate(engine, ref())
    sql(engine, "UPDATE provider_state SET manual_block = true WHERE provider = 'binance_spot'")
    before = counts(engine)
    got = activate(engine, ref())
    assert not got.created and counts(engine) == before


def test_pg_rotation_before_and_after_an_activation(engine):
    seed(engine)
    activate(engine, ref())
    rotate(engine, D2)
    before = counts(engine)
    again = activate(engine, ref())  # the same command with the old identity: identified, never revived
    assert not again.created and again.deployment_current is False and again.is_highest
    assert counts(engine) == before  # no new authorization row and no new audit row
    assert not {f.name for f in dataclasses.fields(again)} & {"effective", "valid", "usable", "allowed", "token"}
    with pytest.raises(WrongDeployment):
        activate(engine, ref(epoch=2))  # a NEW epoch for the rotated-away identity
    assert counts(engine) == before  # refused: nothing was written
    with pytest.raises(WrongDeployment):
        activate(engine, ref(epoch=2, deployment_id=D2), expected=D1)  # ref and expected disagree: before the database
    assert counts(engine) == before
    renewed = activate(engine, ref(epoch=2, deployment_id=D2), expected=D2)
    assert renewed.created and renewed.deployment_current and renewed.authorization.deployment_id == D2


def test_pg_missing_prerequisites_refuse_and_write_nothing(engine):
    with pytest.raises(MissingDeployment):
        activate(engine, ref())
    first_ref = DeploymentRef(OperationKind.DEPLOYMENT_PROVISION, D1, "alice", "first")
    NetworkDeploymentRepository(engine).provision_deployment(first_ref, confirmation_phrase(first_ref))
    with pytest.raises(MissingPolicy):
        activate(engine, ref())
    assert counts(engine)["network_authorization"] == 0


def test_pg_the_database_trigger_remains_a_backstop(engine):
    seed(engine)
    activate(engine, ref())
    activate(engine, ref(epoch=2, reason="renew"))
    h = ref().policy_hash
    insert_sql = ("INSERT INTO network_authorization (capability, epoch, policy_hash, deployment_id, not_before, "
                  "expires_at, lifetime_s, operator, reason, created_at) VALUES ('binance_rest_public', :e, :h, :d, "
                  "now(), now() + make_interval(secs => CAST(:life AS integer) + CAST(:skew AS integer)), "
                  "CAST(:life AS integer), 'x', 'x', now())")
    for params in (dict(e=1, life=60, skew=0), dict(e=2, life=60, skew=0),  # not above the current maximum
                   dict(e=3, life=999999, skew=0),  # above the stored lifetime maximum
                   dict(e=3, life=60, skew=1)):  # expires_at is not not_before plus the lifetime
        with pytest.raises(DBAPIError):
            sql(engine, insert_sql, h=h, d=D1, **params)
    assert counts(engine)["network_authorization"] == 2


def test_pg_a_failed_audit_write_rolls_the_authorization_back(engine):
    seed(engine)
    sql(engine, "ALTER TABLE audit_log RENAME TO audit_log_hidden")
    try:
        with pytest.raises(InternalSchemaMismatch):
            activate(engine, ref())
    finally:
        sql(engine, "ALTER TABLE audit_log_hidden RENAME TO audit_log")
    assert counts(engine)["network_authorization"] == 0


def test_pg_concurrent_activations_of_the_same_epoch_create_exactly_one_row(engine):
    seed(engine)
    same = run_together(lambda: activate(engine, ref()), lambda: activate(engine, ref()),
                        lambda: activate(engine, ref()))
    assert all(not isinstance(r, Exception) for r in same)
    assert sorted(r.created for r in same) == [False, False, True]  # type: ignore[union-attr]
    assert counts(engine)["network_authorization"] == 1
    different = run_together(lambda: activate(engine, ref(epoch=2, reason="a")),
                             lambda: activate(engine, ref(epoch=2, reason="b")))
    assert sum(isinstance(r, OperationConflict) for r in different) == 1
    assert sum(not isinstance(r, Exception) for r in different) == 1
    assert [r[1] for r in auth_rows(engine)] == [1, 2]


def test_pg_a_held_provider_row_makes_activation_time_out_without_changing_anything(engine, monkeypatch):
    seed(engine)
    monkeypatch.setattr(txn, "LOCK_TIMEOUT_MS", 300)
    before = counts(engine)
    with hold(engine, "binance_spot"):
        with pytest.raises(LockTimeout):
            activate(engine, ref())
    assert counts(engine) == before


def test_pg_other_capabilities_do_not_contend_with_each_other(engine):
    seed(engine)
    seed_cap = Capability.COINGECKO_REST_METADATA
    NetworkPolicyRepository(engine).register_policy(PolicyRegisterRef.of(policy_to_canonical(policy(seed_cap))),
                                                    "alice", "seed")
    ws = Capability.BINANCE_WS_NOTIFY
    NetworkPolicyRepository(engine).register_policy(PolicyRegisterRef.of(policy_to_canonical(policy(ws))), "alice",
                                                    "seed")
    with hold(engine, "binance_spot"):  # the legacy gate's row is busy: the other two capabilities are unaffected
        assert activate(engine, ref(seed_cap)).created and activate(engine, ref(ws)).created
    with hold(engine, "coingecko_rest_metadata", "binance_ws_notify"):
        assert activate(engine, ref()).created
    assert {r[0] for r in auth_rows(engine)} == {c.value for c in Capability}


# A provider_state row that carries no restriction, marker or strike (the state the migrations insert it in).
NOT_PRISTINE = ("manual_block IS NOT FALSE OR ban_until IS NOT NULL OR cooldown_until IS NOT NULL OR strikes <> 0 "
                "OR requested_wait_s IS NOT NULL OR in_flight_holder IS NOT NULL OR in_flight_until IS NOT NULL "
                "OR in_flight_epoch <> 0")


def test_pg_a_missing_provider_row_refuses_and_is_never_created(engine):
    cap = Capability.COINGECKO_REST_METADATA
    seed(engine, cap)
    # Fail, never silently reset: only a pristine row may be deleted, because it is re-inserted pristine afterwards.
    assert sql(engine, f"SELECT provider FROM provider_state WHERE {NOT_PRISTINE}") == []  # noqa: S608
    assert sql(engine, "SELECT count(*) FROM provider_state WHERE provider = 'coingecko_rest_metadata'") == [(1,)]
    sql(engine, "DELETE FROM provider_state WHERE provider = 'coingecko_rest_metadata'")
    try:
        with pytest.raises(InternalSchemaMismatch):
            activate(engine, ref(cap))
        assert sql(engine, "SELECT count(*) FROM provider_state WHERE provider = 'coingecko_rest_metadata'") == [(0,)]
    finally:  # a failure to restore propagates: it is never swallowed
        sql(engine, "INSERT INTO provider_state (provider, updated_at) VALUES ('coingecko_rest_metadata', now())")
    assert sql(engine, f"SELECT provider FROM provider_state WHERE {NOT_PRISTINE}") == []  # noqa: S608
    assert sql(engine, "SELECT count(*) FROM provider_state") == [(3,)]
    assert counts(engine)["network_authorization"] == 0


def test_pg_a_commit_that_fails_before_persisting_is_unknown_and_a_key_checked_repeat_creates_one_row(engine):
    seed(engine)
    r = ref()

    def boom(conn):
        raise OperationalError("COMMIT", {}, Driver(None, "connection lost"))
    event.listen(engine, "commit", boom)
    try:
        with pytest.raises(UnknownCommitOutcome) as caught:
            activate(engine, r)
    finally:
        event.remove(engine, "commit", boom)
    assert caught.value.ref is r and counts(engine)["network_authorization"] == 0
    assert activate(engine, r).created and counts(engine)["network_authorization"] == 1  # explicit repeat, same epoch


def test_pg_a_commit_whose_acknowledgement_is_lost_is_unknown_and_a_repeat_creates_no_second_epoch(engine, monkeypatch):
    seed(engine)
    r = ref()
    real = engine.dialect.do_commit

    def lost(dbapi_connection):
        real(dbapi_connection)
        raise OperationalError("COMMIT", {}, Driver(None, "acknowledgement lost"))
    monkeypatch.setattr(engine.dialect, "do_commit", lost)
    with pytest.raises(UnknownCommitOutcome) as caught:
        activate(engine, r)
    monkeypatch.undo()
    assert caught.value.ref is r and counts(engine)["network_authorization"] == 1
    again = activate(engine, r)
    assert not again.created and counts(engine)["network_authorization"] == 1
    assert counts(engine)["audit_log"] == 3  # policy, deployment, one activation: the repeat wrote no audit row


def test_pg_a_database_outage_fails_closed(postgres_db):
    bad = create_engine(make_url(postgres_db).set(port=1), connect_args={"connect_timeout": 2})
    try:
        with pytest.raises(DatabaseUnavailable):
            activate(bad, ref())
    finally:
        bad.dispose()


# ---------- PostgreSQL: revocation (M2-C8e-4d-B) ----------

def revoke_pg(engine, r: RevocationRef):
    return NetworkAuthorizationRepository(engine).revoke_authorization(r, confirmation_phrase(r))


def event_rows(engine):
    return sql(engine, "SELECT capability, epoch, action, operator, reason, created_at "
                       "FROM network_authorization_event ORDER BY capability, epoch")


REVOKED_AUDIT = "SELECT actor, action, detail, at FROM audit_log WHERE action = 'network_authorization_revoked'"


def test_pg_a_first_revocation_stores_one_event_and_one_audit_entry_and_changes_nothing_else(engine):
    seed(engine)
    activate(engine, ref())
    before, base, auths = provider_rows(engine), counts(engine), auth_rows(engine)
    got = revoke_pg(engine, rev())
    assert got.created and got.epoch_is_highest and not got.superseded and got.authorization.epoch == 1
    ((cap, epoch, action, who, why, created_at),) = event_rows(engine)
    assert (cap, epoch, action, who, why) == (CAP.value, 1, "REVOKE", "bob", "stop")
    assert created_at == got.revocation.created_at and created_at.utcoffset() == timedelta(0)
    assert sql(engine, REVOKED_AUDIT) == [("bob", "network_authorization_revoked",
                                          {"capability": CAP.value, "epoch": 1, "reason": "stop"}, created_at)]
    after = counts(engine)
    assert after["network_authorization_event"] == 1 and after["audit_log"] == base["audit_log"] + 1
    assert after["network_authorization"] == base["network_authorization"]
    assert auth_rows(engine) == auths and provider_rows(engine) == before  # nothing modified, no restriction touched
    assert not {f.name for f in dataclasses.fields(got)} & {"effective", "valid", "usable", "allowed", "token"}


def test_pg_an_identical_revocation_repeat_after_a_restart_adds_nothing_and_a_conflicting_one_is_refused(
        engine):
    seed(engine)
    activate(engine, ref())
    first = revoke_pg(engine, rev())
    before = counts(engine)
    fresh = create_engine(engine.url)  # a new engine: nothing is remembered in memory
    try:
        again = revoke_pg(fresh, rev())
        assert not again.created and again.revocation == first.revocation and counts(engine) == before
        for other in (rev(reason="different"), rev(operator="carol")):
            with pytest.raises(OperationConflict):
                revoke_pg(fresh, other)
    finally:
        fresh.dispose()
    assert counts(engine) == before and len(event_rows(engine)) == 1


def test_pg_a_missing_authorization_is_refused_and_writes_nothing(engine):
    seed(engine)
    before = counts(engine)
    with pytest.raises(MissingAuthorization):
        revoke_pg(engine, rev())  # nothing was ever activated
    activate(engine, ref())
    base = counts(engine)
    with pytest.raises(MissingAuthorization):
        revoke_pg(engine, rev(epoch=2))  # a future epoch is not an authorization
    assert counts(engine) == base and before["network_authorization_event"] == 0 == base["network_authorization_event"]


def test_pg_revoking_the_highest_epoch_leaves_older_ones_alone_and_a_new_epoch_is_a_new_activation(engine):
    seed(engine)
    activate(engine, ref())
    activate(engine, ref(epoch=2, reason="renew"))
    older = revoke_pg(engine, rev(epoch=1))
    assert older.created and older.superseded and not older.epoch_is_highest
    assert [e[1] for e in event_rows(engine)] == [1]  # the highest epoch is not revoked by revoking an older one
    top = revoke_pg(engine, rev(epoch=2, reason="stop again"))
    assert top.created and top.epoch_is_highest and not top.superseded
    assert [e[1] for e in event_rows(engine)] == [1, 2] and [r[1] for r in auth_rows(engine)] == [1, 2]
    renewed = activate(engine, ref(epoch=3, reason="again"))  # nothing is revived: only a new epoch is usable
    assert renewed.created and renewed.revoked is False and renewed.is_highest
    assert [e[1] for e in event_rows(engine)] == [1, 2]


def test_pg_an_expired_epoch_can_be_revoked(engine):
    seed(engine)
    activate(engine, ref(lifetime_s=1))  # the shortest lifetime the schema allows: no bypass of any constraint
    sql(engine, "SELECT pg_sleep(1.3)")
    assert sql(engine, "SELECT clock_timestamp() > expires_at FROM network_authorization") == [(True,)]
    assert revoke_pg(engine, rev()).created and len(event_rows(engine)) == 1


def test_pg_a_rotated_away_authorization_can_still_be_revoked(engine):
    seed(engine)
    activate(engine, ref())
    rotate(engine, D2)
    got = revoke_pg(engine, rev())
    assert got.created and got.authorization.deployment_id == D1 and len(event_rows(engine)) == 1


def test_pg_a_manual_block_a_ban_and_a_cooldown_never_stop_a_revocation_and_are_never_cleared(engine):
    seed(engine)
    for epoch in (1, 2, 3):
        activate(engine, ref(epoch=epoch))
    try:
        sql(engine, "UPDATE provider_state SET manual_block = true WHERE provider = 'binance_spot'")
        before = provider_rows(engine)
        assert revoke_pg(engine, rev(epoch=1)).created and provider_rows(engine) == before
        sql(engine, "UPDATE provider_state SET manual_block = false, ban_until = now() + interval '1 hour' "
                    "WHERE provider = 'binance_spot'")
        before = provider_rows(engine)
        assert revoke_pg(engine, rev(epoch=2)).created and provider_rows(engine) == before
        sql(engine, "UPDATE provider_state SET ban_until = NULL, cooldown_until = now() + interval '1 hour' "
                    "WHERE provider = 'binance_spot'")
        before = provider_rows(engine)
        assert revoke_pg(engine, rev(epoch=3)).created and provider_rows(engine) == before
    finally:  # the test's own restriction is removed here; a failure to do so propagates
        sql(engine, "UPDATE provider_state SET manual_block = false, ban_until = NULL, cooldown_until = NULL "
                    "WHERE provider = 'binance_spot'")
    assert sql(engine, f"SELECT provider FROM provider_state WHERE {NOT_PRISTINE}") == []  # noqa: S608
    assert [e[1] for e in event_rows(engine)] == [1, 2, 3]


def test_pg_revocation_events_are_append_only(engine):
    seed(engine)
    activate(engine, ref())
    revoke_pg(engine, rev())
    before = event_rows(engine)
    for statement in ("UPDATE network_authorization_event SET reason = 'x'", "DELETE FROM network_authorization_event",
                      "TRUNCATE network_authorization_event",
                      "INSERT INTO network_authorization_event "
                      "(capability, epoch, action, operator, reason, created_at) "
                      "VALUES ('binance_rest_public', 1, 'REVOKE', 'x', 'x', now())",  # the key already exists
                      "UPDATE network_authorization SET reason = 'x'", "DELETE FROM network_authorization"):
        with pytest.raises(DBAPIError):
            sql(engine, statement)
    assert event_rows(engine) == before and len(auth_rows(engine)) == 1


def test_pg_a_failed_audit_write_rolls_the_revocation_back(engine):
    seed(engine)
    activate(engine, ref())
    base = counts(engine)
    sql(engine, "ALTER TABLE audit_log RENAME TO audit_log_hidden")
    try:
        with pytest.raises(InternalSchemaMismatch):
            revoke_pg(engine, rev())
    finally:
        sql(engine, "ALTER TABLE audit_log_hidden RENAME TO audit_log")
    assert event_rows(engine) == [] and counts(engine) == base


def test_pg_a_held_provider_row_makes_revocation_time_out_without_changing_anything(engine, monkeypatch):
    seed(engine)
    activate(engine, ref())
    monkeypatch.setattr(txn, "LOCK_TIMEOUT_MS", 300)
    before = counts(engine)
    with hold(engine, "binance_spot"):
        with pytest.raises(LockTimeout):
            revoke_pg(engine, rev())
    assert counts(engine) == before
    assert revoke_pg(engine, rev()).created  # a timed-out revocation is simply repeated by the operator


def test_pg_a_revocation_commit_that_fails_before_persisting_is_unknown_and_a_key_checked_repeat_creates_one_event(
        engine):
    seed(engine)
    activate(engine, ref())
    r = rev()

    def boom(conn):
        raise OperationalError("COMMIT", {}, Driver(None, "connection lost"))
    event.listen(engine, "commit", boom)
    try:
        with pytest.raises(UnknownCommitOutcome) as caught:
            revoke_pg(engine, r)
    finally:
        event.remove(engine, "commit", boom)
    assert caught.value.ref is r and event_rows(engine) == []
    assert revoke_pg(engine, r).created and len(event_rows(engine)) == 1  # explicit repeat of the same epoch


def test_pg_a_revocation_whose_acknowledgement_is_lost_is_unknown_and_a_repeat_adds_no_second_event(engine,
                                                                                                    monkeypatch):
    seed(engine)
    activate(engine, ref())
    base = counts(engine)
    r = rev()
    real = engine.dialect.do_commit

    def lost(dbapi_connection):
        real(dbapi_connection)
        raise OperationalError("COMMIT", {}, Driver(None, "acknowledgement lost"))
    monkeypatch.setattr(engine.dialect, "do_commit", lost)
    with pytest.raises(UnknownCommitOutcome) as caught:
        revoke_pg(engine, r)
    monkeypatch.undo()
    assert caught.value.ref is r and len(event_rows(engine)) == 1
    again = revoke_pg(engine, r)
    assert not again.created and len(event_rows(engine)) == 1
    assert counts(engine)["audit_log"] == base["audit_log"] + 1  # the repeat wrote no second audit row


def test_pg_a_revocation_during_a_database_outage_fails_closed(postgres_db):
    bad = create_engine(make_url(postgres_db).set(port=1), connect_args={"connect_timeout": 2})
    try:
        with pytest.raises(DatabaseUnavailable):
            revoke_pg(bad, rev())
    finally:
        bad.dispose()
