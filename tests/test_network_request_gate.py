"""The PostgreSQL capability request gate, check path only (M2-C8e-5c-B).

Part 1 is offline: a recording fake transaction layer drives the real gate code (no connection is ever made).
Part 2 uses the guarded disposable PostgreSQL fixture and is skipped locally without TEST_POSTGRES_URL, so a local run
does NOT show it to pass; it runs in CI. Nothing here touches the network or the configured database.
"""
import ast
import inspect
import math
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

from tests.test_network_authorization_concurrency import (
    failing_commit,
    lost_acknowledgement,
    register,
    seed_all,
)
from tests.test_network_authorization_contract import D2, policy
from tests.test_network_authorization_repository import (
    CAP,
    D1,
    EXPECTED,
    NOT_PRISTINE,
    NOW,
    STATE_OF,
    activate,
    auth_row,
    dep_row,
    event_row,
    ref,
    rev,
    revoke_pg,
    rotate,
    seed,
    snap_row,
    sql,
)
from tests.test_network_deployment_concurrency import hold, hygienic, wait_until
from tests.test_network_policy_repository import fake_pg_engine
from tradeplat.market_data import _network_repository_txn as txn
from tradeplat.market_data import network_permission_contract as pc
from tradeplat.market_data import network_request_gate as gate_mod
from tradeplat.market_data import provider_gate as legacy
from tradeplat.market_data.network_authorization_contract import (
    DatabaseUnavailable,
    InternalSchemaMismatch,
    LockTimeout,
    StatementTimeout,
    UnknownCommitOutcome,
)
from tradeplat.market_data.network_capabilities import Capability, DeploymentIdentity, policy_hash
from tradeplat.market_data.network_permission_contract import PermissionRefusalCode as Code
from tradeplat.market_data.network_request_gate import CapabilityGateRefused, CapabilityRequestGate
from tradeplat.market_data.provider_state import ALLOWED_PROVIDERS, SessionLost
from tradeplat.market_data.providers.base import (
    GeoRestricted,
    ProviderBanned,
    ProviderGateUnavailable,
    RateLimited,
    RequestGate,
)
from tradeplat.market_data.providers.http import HttpPolicy

SOURCE = Path(gate_mod.__file__)
ROOT = SOURCE.parents[2]
PATH = "/v1/one"
HOLDER = "11111111-1111-4111-8111-111111111111"
OTHER = "22222222-2222-4222-8222-222222222222"
CAPS = list(Capability)
TTL = timedelta(seconds=30 + 30)  # deadline_s 30 plus the marker margin


# ---------- offline world: one provider row and the highest facts, in memory ----------

class ProviderRow:
    """The provider_state row. Every attribute write is recorded: a check may write ONLY the marker columns."""

    def __init__(self, provider: str, **over: object) -> None:
        object.__setattr__(self, "writes", [])
        for k, v in dict(provider=provider, manual_block=False, ban_until=None, cooldown_until=None, strikes=0,
                         last_restriction_kind=None, last_http_status=None, last_restriction_at=None,
                         requested_wait_s=None, in_flight_holder=None, in_flight_epoch=0, in_flight_until=None,
                         updated_at=None).items():
            object.__setattr__(self, k, v)
        for k, v in over.items():
            object.__setattr__(self, k, v)

    def __setattr__(self, name: str, value: object) -> None:
        self.writes.append(name)
        object.__setattr__(self, name, value)


class Rows(list):
    def first(self):
        return self[0] if self else None


class World:
    def __init__(self, cap: Capability = CAP, *, provider=None, auths=None, deps=None, snaps=None, revocations=(),
                 missing=False, now=NOW) -> None:
        self.cap, self.now, self.missing = cap, now, missing
        self.row = provider or ProviderRow(STATE_OF[cap])
        self.auths = [auth_row(1, cap)] if auths is None else list(auths)
        self.deps = [dep_row()] if deps is None else list(deps)
        self.snaps = [snap_row(cap)] if snaps is None else list(snaps)
        self.revocations = list(revocations)
        self.events: list[tuple] = []
        self.txns, self.commit_error, self.body_error = 0, None, None

    def scalars(self, stmt):
        sql_, params = str(stmt), stmt.compile().params
        if "FROM provider_state" in sql_:
            assert "FOR UPDATE" in sql_
            self.events.append(("lock", params["provider_1"]))
            return Rows([] if self.missing else [self.row])
        if self.body_error is not None:
            raise self.body_error
        if "FROM network_deployment" in sql_:
            self.events.append(("deployment",))
            return Rows(sorted(self.deps, key=lambda r: -r.generation)[:1])
        if "FROM network_authorization_event" in sql_:
            self.events.append(("revocation",))
            return Rows(r for r in self.revocations if r.epoch == params["epoch_1"])
        if "FROM network_authorization" in sql_:
            self.events.append(("authorization",))
            return Rows(sorted(self.auths, key=lambda r: -r.epoch)[:1])
        if "FROM network_policy_snapshot" in sql_:
            self.events.append(("snapshot",))
            return Rows(r for r in self.snaps if r.policy_hash == params["policy_hash_1"])
        raise AssertionError(sql_)


def make(monkeypatch, world: World | None = None, cap: Capability = CAP, deadline_s: float = 30.0,
         holder: str = HOLDER, **over) -> tuple[CapabilityRequestGate, World]:
    world = world or World(cap)

    @contextmanager
    def fake_txn(engine, **kwargs):
        world.txns += 1
        yield world
        if world.commit_error is not None:
            raise world.commit_error

    monkeypatch.setattr(gate_mod, "short_txn", fake_txn)
    monkeypatch.setattr(gate_mod, "db_now", lambda s: (s.events.append(("clock",)), s.now)[1])
    kwargs = dict(deadline_s=deadline_s, holder_id=holder)
    kwargs.update(over)
    return CapabilityRequestGate(fake_pg_engine(), cap, policy(cap), EXPECTED, **kwargs), world  # type: ignore[arg-type]


MARKER = ["in_flight_holder", "in_flight_epoch", "in_flight_until", "updated_at"]


# ---------- constructor ----------

def build(**over):
    kwargs = dict(engine=fake_pg_engine(), capability=CAP, policy=policy(CAP), expected_deployment=EXPECTED,
                  deadline_s=30.0)
    kwargs.update(over)
    return CapabilityRequestGate(**kwargs)


def test_a_valid_gate_is_constructed_without_any_database_access():
    gate = build()
    assert gate.ended is False


def test_the_deadline_has_no_default_and_the_holder_is_generated():
    assert inspect.signature(CapabilityRequestGate).parameters["deadline_s"].default is inspect.Parameter.empty
    with pytest.raises(TypeError):
        CapabilityRequestGate(fake_pg_engine(), CAP, policy(CAP), EXPECTED)  # type: ignore[call-arg]
    a, b = build(), build()
    assert a._holder != b._holder and len(a._holder) == 36  # noqa: SLF001


def test_only_postgresql_engines_are_accepted_and_nothing_connects():
    with pytest.raises(ProviderGateUnavailable) as caught:
        build(engine=create_engine("sqlite://"))
    assert caught.value.request_sent is False
    with pytest.raises(Exception, match="engine"):
        build(engine=object())


@pytest.mark.parametrize("over", [dict(capability="binance_rest_public"), dict(capability=None),
                                  dict(policy=None), dict(policy=policy(CAP, hosts=())),
                                  dict(policy=policy(CAP, max_lifetime_s=None)),
                                  dict(policy=policy(Capability.COINGECKO_REST_METADATA)),
                                  dict(expected_deployment=D1), dict(expected_deployment=None)])
def test_a_wrong_or_incomplete_argument_is_refused(over):
    with pytest.raises(ValueError):
        build(**over)


@pytest.mark.parametrize("deadline", [0, -1, math.nan, math.inf, -math.inf, True, "30", None, 3600.5, 10**9])
def test_an_invalid_deadline_is_refused(deadline):
    with pytest.raises(ValueError):
        build(deadline_s=deadline)


@pytest.mark.parametrize("deadline", [0.001, 0.2, 1, 30, 30.0, 3600, 3600.0])
def test_a_finite_positive_deadline_up_to_the_ceiling_is_accepted(deadline):
    assert build(deadline_s=deadline).ended is False


@pytest.mark.parametrize("holder", ["", "x", "AAAAAAAA-AAAA-4AAA-8AAA-AAAAAAAAAAAA",
                                    "00000000-0000-0000-0000-000000000000", HOLDER + " ", HOLDER.replace("-", ""), 5,
                                    b"x", "{" + HOLDER + "}", "urn:uuid:" + HOLDER])
def test_an_invalid_holder_is_refused(holder):
    with pytest.raises(ValueError):
        build(holder_id=holder)


def test_a_canonical_holder_is_accepted():
    assert build(holder_id=HOLDER)._holder == HOLDER  # noqa: SLF001


def test_the_inherited_limits_are_pinned_to_the_legacy_gate():
    assert gate_mod.MARKER_MARGIN_S == legacy.MARKER_MARGIN_S
    legacy.PostgresRequestGate(fake_pg_engine(), deadline_s=gate_mod.MAX_DEADLINE_S)  # accepted by the legacy gate
    with pytest.raises(ValueError):
        legacy.PostgresRequestGate(fake_pg_engine(), deadline_s=gate_mod.MAX_DEADLINE_S + 0.5)
    with pytest.raises(ValueError):
        build(deadline_s=gate_mod.MAX_DEADLINE_S + 0.5)


def test_the_marker_lifetime_covers_the_transport_deadline_and_stays_bounded():
    default = HttpPolicy().deadline_s  # the transport's own total time for one call, retries and waits included
    assert 0 < default <= gate_mod.MAX_DEADLINE_S
    for deadline in (0.2, default, float(gate_mod.MAX_DEADLINE_S)):
        ttl = timedelta(seconds=math.ceil(deadline) + gate_mod.MARKER_MARGIN_S)
        ceiling = timedelta(seconds=gate_mod.MAX_DEADLINE_S + gate_mod.MARKER_MARGIN_S)
        assert timedelta(seconds=deadline) < ttl <= ceiling


# ---------- the request, before any database access ----------

@pytest.mark.parametrize("path, code", [
    ("", Code.INVALID_REQUEST), (None, Code.INVALID_REQUEST), (5, Code.INVALID_REQUEST),
    (b"/v1/one", Code.INVALID_REQUEST), ("/" + "a" * 200, Code.INVALID_REQUEST),
    ("/v1/two", Code.UNKNOWN_ENDPOINT), ("/v1/one?x=1", Code.UNKNOWN_ENDPOINT), ("/v1/one/", Code.UNKNOWN_ENDPOINT),
    ("/V1/ONE", Code.UNKNOWN_ENDPOINT), ("/v1/*", Code.UNKNOWN_ENDPOINT), ("https://a.example.test/v1/one",
                                                                           Code.UNKNOWN_ENDPOINT)])
def test_a_bad_endpoint_is_refused_before_any_transaction(monkeypatch, path, code):
    gate, world = make(monkeypatch)
    with pytest.raises(CapabilityGateRefused) as caught:
        gate.check(path)
    assert caught.value.code is code and caught.value.request_sent is False
    assert world.txns == 0 and world.events == [] and gate.ended is False


# ---------- the accepted path ----------

def test_a_valid_check_locks_then_reads_the_clock_then_every_fact_then_writes_only_the_marker(monkeypatch):
    gate, world = make(monkeypatch)
    assert gate.check(PATH) is None
    assert world.events == [("lock", "binance_spot"), ("clock",), ("deployment",), ("authorization",),
                            ("revocation",), ("snapshot",)]
    row = world.row
    assert (row.in_flight_holder, row.in_flight_epoch, row.in_flight_until) == (HOLDER, 1, NOW + TTL)
    assert row.updated_at == NOW
    assert sorted(set(row.writes)) == sorted(MARKER) and len(row.writes) == 4  # nothing else was written
    assert row.strikes == 0 and row.manual_block is False and row.ban_until is None


def test_the_session_keeps_the_epoch_only_after_a_successful_commit(monkeypatch):
    row = ProviderRow("binance_spot", in_flight_holder=OTHER, in_flight_epoch=4,
                      in_flight_until=NOW - timedelta(seconds=1))
    gate, world = make(monkeypatch, World(provider=row))
    assert gate._epoch is None  # noqa: SLF001
    gate.check(PATH)
    assert gate._epoch == 5  # noqa: SLF001


def test_a_database_error_message_never_reaches_the_caller(monkeypatch):
    gate, _ = make(monkeypatch)

    @contextmanager
    def failing(engine, **kwargs):
        error = LockTimeout()
        error.args = ("SELECT secret FROM provider_state password=hunter2",)
        raise error
        yield

    monkeypatch.setattr(gate_mod, "short_txn", failing)
    with pytest.raises(ProviderGateUnavailable) as caught:
        gate.check(PATH)
    assert "hunter2" not in str(caught.value) + repr(caught.value)


def test_a_second_check_by_the_same_gate_renews_the_same_marker(monkeypatch):
    gate, world = make(monkeypatch)
    gate.check(PATH)
    world.now = NOW + timedelta(seconds=20)
    gate.check(PATH)
    assert (world.row.in_flight_holder, world.row.in_flight_epoch) == (HOLDER, 1)
    assert world.row.in_flight_until == NOW + timedelta(seconds=20) + TTL


@pytest.mark.parametrize("cap", CAPS)
def test_each_capability_locks_and_writes_only_its_own_row(monkeypatch, cap):
    gate, world = make(monkeypatch, cap=cap)
    gate.check(PATH)
    assert world.events[0] == ("lock", STATE_OF[cap]) and world.row.provider == STATE_OF[cap]
    assert [e for e in world.events if e[0] == "lock"] == [("lock", STATE_OF[cap])]  # exactly one row, once


def test_stored_policy_bytes_may_arrive_as_a_memoryview(monkeypatch):
    snap = snap_row(CAP)
    snap.canonical_policy = memoryview(snap.canonical_policy)
    gate, world = make(monkeypatch, World(CAP, snaps=[snap]))
    assert gate.check(PATH) is None and world.row.in_flight_epoch == 1


def test_a_write_of_the_marker_is_never_permission_without_a_commit(monkeypatch):
    gate, world = make(monkeypatch)
    world.commit_error = UnknownCommitOutcome()
    with pytest.raises(ProviderGateUnavailable):
        gate.check(PATH)
    assert gate._epoch is None and gate.ended is True  # noqa: SLF001  (no permission state was kept)


# ---------- refusals: fixed codes, nothing written, the session stays usable ----------

def expired():
    return auth_row(1, expires_at=NOW - timedelta(seconds=1), not_before=NOW - timedelta(hours=1, seconds=1))


def tampered():
    other = snap_row(CAP)
    other.canonical_policy = policy_bytes_other()
    return other


def policy_bytes_other() -> bytes:
    from tradeplat.market_data.network_capabilities import policy_to_canonical
    return policy_to_canonical(policy(CAP, hosts=("b.example.test",)))


@pytest.mark.parametrize("build_world, code", [
    (lambda: World(auths=[]), Code.MISSING_AUTHORIZATION),
    (lambda: World(deps=[]), Code.MISSING_DEPLOYMENT),
    (lambda: World(deps=[dep_row(1), dep_row(2, D2)]), Code.WRONG_DEPLOYMENT),
    (lambda: World(revocations=[event_row(1)]), Code.REVOKED),
    (lambda: World(auths=[expired()]), Code.EXPIRED),
    (lambda: World(auths=[auth_row(1, not_before=NOW + timedelta(minutes=1), expires_at=NOW + timedelta(minutes=61))]),
     Code.MISSING_AUTHORIZATION),
    (lambda: World(snaps=[]), Code.MISSING_POLICY),
    (lambda: World(snaps=[tampered()]), Code.CORRUPT_FACTS),
    (lambda: World(auths=[auth_row(1, policy_hash="a" * 64)]), Code.MISSING_POLICY),
    (lambda: World(auths=[auth_row(1, lifetime_s=0)]), Code.CORRUPT_FACTS),  # a malformed stored row
    (lambda: World(deps=[dep_row(1, "not-a-uuid")]), Code.CORRUPT_FACTS),
])
def test_a_refused_check_has_a_fixed_code_writes_nothing_and_leaves_the_session_usable(monkeypatch, build_world, code):
    gate, world = make(monkeypatch, build_world())
    with pytest.raises(CapabilityGateRefused) as caught:
        gate.check(PATH)
    err = caught.value
    assert err.code is code and str(err) == pc.MESSAGES[code] and err.request_sent is False and err.endpoint == PATH
    assert err.requires_operator is True and err.__cause__ is None
    assert world.row.writes == [] and world.row.in_flight_holder is None and world.row.in_flight_epoch == 0
    assert gate.ended is False and world.txns == 1


def test_a_policy_that_differs_from_the_authorized_one_is_a_mismatch(monkeypatch):
    other = policy(CAP, endpoints=("/v1/one", "/v1/three"))
    world = World(CAP)

    @contextmanager
    def fake_txn(engine, **kwargs):
        yield world

    monkeypatch.setattr(gate_mod, "short_txn", fake_txn)
    monkeypatch.setattr(gate_mod, "db_now", lambda s: NOW)
    gate = CapabilityRequestGate(fake_pg_engine(), CAP, other, EXPECTED, deadline_s=30.0, holder_id=HOLDER)
    with pytest.raises(CapabilityGateRefused) as caught:
        gate.check(PATH)
    assert caught.value.code is Code.POLICY_MISMATCH and world.row.writes == []
    assert policy_hash(other) != policy_hash(policy(CAP))


def test_a_refusal_after_a_marker_exists_neither_renews_nor_clears_it(monkeypatch):
    gate, world = make(monkeypatch)
    gate.check(PATH)
    held = (world.row.in_flight_holder, world.row.in_flight_epoch, world.row.in_flight_until)
    world.revocations.append(event_row(1))
    world.now = NOW + timedelta(seconds=5)
    world.row.writes.clear()
    with pytest.raises(CapabilityGateRefused) as caught:
        gate.check(PATH)  # a retry is a new request: it is verified again
    assert caught.value.code is Code.REVOKED and world.row.writes == []
    assert (world.row.in_flight_holder, world.row.in_flight_epoch, world.row.in_flight_until) == held


def test_revocation_and_expiry_between_attempts_stop_the_next_attempt(monkeypatch):
    gate, world = make(monkeypatch)
    gate.check(PATH)
    world.now = NOW + timedelta(hours=2)  # past the expiry of the stored authorization
    with pytest.raises(CapabilityGateRefused) as caught:
        gate.check(PATH)
    assert caught.value.code is Code.EXPIRED


# ---------- restrictions: authorization first, then the existing typed policy ----------

@pytest.mark.parametrize("over, kind", [
    (dict(manual_block=True), GeoRestricted),
    (dict(ban_until=NOW + timedelta(minutes=5)), ProviderBanned),
    (dict(cooldown_until=NOW + timedelta(minutes=5)), RateLimited)])
def test_an_active_restriction_keeps_its_own_typed_error_and_writes_nothing(monkeypatch, over, kind):
    gate, world = make(monkeypatch, World(provider=ProviderRow("binance_spot", **over)))
    with pytest.raises(kind) as caught:
        gate.check(PATH)
    assert type(caught.value) is kind and caught.value.request_sent is False and caught.value.endpoint == PATH
    assert world.row.writes == [] and world.row.in_flight_holder is None and gate.ended is False
    if kind is not GeoRestricted:
        assert caught.value.retry_after_s == pytest.approx(300.0)


def test_the_precedence_is_manual_block_then_ban_then_cooldown(monkeypatch):
    row = ProviderRow("binance_spot", manual_block=True, ban_until=NOW + timedelta(minutes=5),
                      cooldown_until=NOW + timedelta(minutes=5))
    gate, _ = make(monkeypatch, World(provider=row))
    with pytest.raises(GeoRestricted):
        gate.check(PATH)
    row2 = ProviderRow("binance_spot", ban_until=NOW + timedelta(minutes=5), cooldown_until=NOW + timedelta(minutes=5))
    gate2, _ = make(monkeypatch, World(provider=row2))
    with pytest.raises(ProviderBanned):
        gate2.check(PATH)


def test_a_failed_authorization_is_reported_before_a_restriction(monkeypatch):
    row = ProviderRow("binance_spot", ban_until=NOW + timedelta(minutes=5))
    gate, _ = make(monkeypatch, World(provider=row, revocations=[event_row(1)]))
    with pytest.raises(CapabilityGateRefused) as caught:
        gate.check(PATH)
    assert caught.value.code is Code.REVOKED


def test_an_expired_restriction_no_longer_refuses_and_history_is_preserved(monkeypatch):
    row = ProviderRow("binance_spot", strikes=3, ban_until=NOW - timedelta(seconds=1), manual_block=False)
    gate, world = make(monkeypatch, World(provider=row))
    gate.check(PATH)
    assert row.strikes == 3 and row.ban_until == NOW - timedelta(seconds=1)
    assert sorted(set(row.writes)) == sorted(MARKER)


def test_a_restriction_that_the_policy_does_not_raise_fails_closed(monkeypatch):
    gate, world = make(monkeypatch, World(provider=ProviderRow("binance_spot", ban_until=NOW + timedelta(minutes=5))))
    monkeypatch.setattr(gate_mod, "authorize_request", lambda *a, **k: SimpleNamespace(in_flight_holder="x"))
    with pytest.raises(CapabilityGateRefused) as caught:
        gate.check(PATH)
    assert caught.value.code is Code.CORRUPT_FACTS and world.row.writes == []


# ---------- the marker ----------

def test_a_live_foreign_marker_refuses_temporarily_and_changes_nothing(monkeypatch):
    row = ProviderRow("binance_spot", in_flight_holder=OTHER, in_flight_epoch=4,
                      in_flight_until=NOW + timedelta(seconds=10))
    gate, world = make(monkeypatch, World(provider=row))
    with pytest.raises(ProviderGateUnavailable) as caught:
        gate.check(PATH)
    assert caught.value.request_sent is False and caught.value.endpoint == PATH and not isinstance(
        caught.value, CapabilityGateRefused)
    assert row.writes == [] and (row.in_flight_holder, row.in_flight_epoch) == (OTHER, 4) and gate.ended is False


def test_an_expired_foreign_marker_is_taken_over_with_the_next_epoch(monkeypatch):
    row = ProviderRow("binance_spot", in_flight_holder=OTHER, in_flight_epoch=4,
                      in_flight_until=NOW - timedelta(seconds=1))
    gate, world = make(monkeypatch, World(provider=row))
    gate.check(PATH)
    assert (row.in_flight_holder, row.in_flight_epoch, row.in_flight_until) == (HOLDER, 5, NOW + TTL)


def test_losing_the_marker_ends_the_session_for_good(monkeypatch):
    gate, world = make(monkeypatch)
    gate.check(PATH)
    world.row.in_flight_holder, world.row.in_flight_epoch = OTHER, 2  # displaced
    with pytest.raises(SessionLost) as first:
        gate.check(PATH)
    assert first.value.request_sent is False and gate.ended is True
    txns = world.txns
    with pytest.raises(SessionLost):
        gate.check(PATH)
    assert world.txns == txns  # an ended session never touches the database again


def test_a_restart_is_a_new_holder_that_waits_out_the_old_marker(monkeypatch):
    gate, world = make(monkeypatch)
    gate.check(PATH)
    restarted, _ = make(monkeypatch, world, holder=OTHER)
    with pytest.raises(ProviderGateUnavailable):
        restarted.check(PATH)  # the old marker is still live
    world.now = NOW + TTL + timedelta(seconds=1)
    restarted.check(PATH)
    assert (world.row.in_flight_holder, world.row.in_flight_epoch) == (OTHER, 2)


# ---------- failures ----------

def test_an_unknown_commit_ends_the_session_and_is_never_retried(monkeypatch):
    gate, world = make(monkeypatch)
    world.commit_error = UnknownCommitOutcome()
    with pytest.raises(ProviderGateUnavailable) as caught:
        gate.check(PATH)
    assert caught.value.request_sent is False and "confirmed" in str(caught.value) and gate.ended is True
    assert world.txns == 1
    with pytest.raises(SessionLost):
        gate.check(PATH)
    assert world.txns == 1


@pytest.mark.parametrize("error", [LockTimeout, StatementTimeout, DatabaseUnavailable, InternalSchemaMismatch])
def test_known_database_failures_become_fixed_errors_and_the_session_survives(monkeypatch, error):
    gate, world = make(monkeypatch)

    @contextmanager
    def failing(engine, **kwargs):
        raise error()
        yield

    monkeypatch.setattr(gate_mod, "short_txn", failing)
    with pytest.raises(ProviderGateUnavailable) as caught:
        gate.check(PATH)
    err = caught.value
    assert err.request_sent is False and err.endpoint == PATH and err.__cause__ is None
    assert not isinstance(err, CapabilityGateRefused)
    hygienic(err)
    assert gate.ended is False and world.row.writes == []


def test_a_missing_provider_row_refuses_before_anything_else_is_read(monkeypatch):
    gate, world = make(monkeypatch, World(missing=True))
    with pytest.raises(ProviderGateUnavailable):
        gate.check(PATH)
    assert world.events == [("lock", "binance_spot")] and world.row.writes == [] and gate.ended is False


def test_an_unreadable_provider_row_is_corrupt_before_any_fact_is_read(monkeypatch):
    gate, world = make(monkeypatch, World(provider=ProviderRow("binance_spot", manual_block="yes")))
    with pytest.raises(CapabilityGateRefused) as caught:
        gate.check(PATH)
    assert caught.value.code is Code.CORRUPT_FACTS and world.events == [("lock", "binance_spot"), ("clock",)]


def test_an_unexpected_programming_error_propagates_and_ends_the_session(monkeypatch):
    gate, world = make(monkeypatch)
    world.body_error = RuntimeError("a bug")
    with pytest.raises(RuntimeError):
        gate.check(PATH)
    assert gate.ended is True and world.row.writes == []
    with pytest.raises(SessionLost):
        gate.check(PATH)


def test_no_caller_text_reaches_an_error(monkeypatch):
    gate, _ = make(monkeypatch, World(revocations=[event_row(1)]))
    secret = "/SECRET-" + "x" * 20
    with pytest.raises(CapabilityGateRefused) as caught:
        gate.check(secret)
    assert "SECRET" not in str(caught.value) + repr(caught.value) and caught.value.endpoint == secret
    with pytest.raises(CapabilityGateRefused) as caught:
        gate.check(PATH)
    assert "SECRET" not in str(caught.value) + repr(caught.value)


def test_pure_verification_alone_is_never_permission(monkeypatch):
    gate, world = make(monkeypatch)
    monkeypatch.setattr(gate_mod, "authorize_request", lambda *a, **k: (_ for _ in ()).throw(
        ProviderGateUnavailable("another session holds the in-flight marker", request_sent=False)))
    with pytest.raises(ProviderGateUnavailable):
        gate.check(PATH)  # the facts were fine, the marker was not: no permission
    assert world.row.writes == [] and gate._epoch is None  # noqa: SLF001


# ---------- the surface and the isolation of the module ----------

def test_the_gate_exposes_the_three_protocol_methods_and_four_read_only_properties():
    public = {n for n in dir(CapabilityRequestGate) if not n.startswith("_")}
    # capability and policy_hash: read-only identity evidence added in C8f-C-B, no I/O and no state
    assert public == {"check", "record", "finish", "ended", "finish_status", "capability", "policy_hash"}
    gate = build()
    assert isinstance(gate, RequestGate)  # structural only: it is not trusted and authorizes nothing by itself
    assert not [n for n in vars(gate) if "session" in n.lower() or "connection" in n.lower()]


def test_the_legacy_gate_and_its_allowlist_are_untouched():
    assert ALLOWED_PROVIDERS == frozenset({"binance_spot"})
    text_ = (ROOT / "tradeplat" / "market_data" / "provider_gate.py").read_text(encoding="utf-8")
    assert "network_request_gate" not in text_ and "CapabilityRequestGate" not in text_
    assert not hasattr(legacy, "CapabilityRequestGate")


def test_the_module_is_isolated_from_the_network_the_transport_and_the_legacy_gate():
    source = SOURCE.read_text(encoding="utf-8")
    tree = ast.parse(source)
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported |= {a.name.split(".")[0] for a in node.names}
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0 and node.module
            imported.add(node.module)
    assert not imported & {"ht" + "tpx", "soc" + "ket", "req" + "uests", "url" + "lib", "asyncio", "time", "os",
                           "random"}
    assert not [m for m in imported if "providers.http" in m or "provider_gate" in m or "lease" in m]
    for needle in ("provider_gate", "Transport", "ht" + "tpx", "soc" + "ket", "url" + "lib", "os.environ", "getenv",
                   "sle" + "ep", "trading", "api_key", "password"):
        assert needle not in source, needle
    calls = {n.func.attr for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)}
    assert "threading" in imported and "Thread" not in source and "Timer" not in source  # one Lock, no threads
    assert not calls & {"now", "utcnow", "today", "time", "monotonic", "sleep", "connect", "begin", "execute",
                        "commit", "rollback"}
    public = {n for n in dir(gate_mod) if not n.startswith("_")}
    assert not {n for n in public if any(w in n.lower() for w in ("token", "grant", "transport", "factory"))}


def test_no_production_module_imports_the_gate():
    users = sorted(p.relative_to(ROOT).as_posix() for p in (ROOT / "tradeplat").rglob("*.py")
                   if p != SOURCE and "network_request_gate" in p.read_text(encoding="utf-8"))
    scripts = [p.name for p in (ROOT / "scripts").rglob("*.py") if "network_request_gate" in p.read_text("utf-8")]
    assert users == ["tradeplat/market_data/network_session.py"] and scripts == []  # C8f-C-C-C-B: one session


def test_this_module_neither_sleeps_nor_touches_the_network():
    source = Path(__file__).read_text(encoding="utf-8")
    for needle in ("sle" + "ep(", "ht" + "tpx", "soc" + "ket", "req" + "uests", "url" + "lib"):
        assert needle not in source, needle


# ======================= part 2: real PostgreSQL (CI only) =======================

RESET = ("UPDATE provider_state SET manual_block = false, ban_until = NULL, cooldown_until = NULL, strikes = 0, "
         "requested_wait_s = NULL, last_restriction_kind = NULL, last_http_status = NULL, last_restriction_at = NULL, "
         "in_flight_holder = NULL, in_flight_until = NULL, in_flight_epoch = 0")


@pytest.fixture
def engine(postgres_db):
    e = create_engine(postgres_db, pool_size=8, max_overflow=4)
    with e.connect() as c:  # fail, never silently reset: every test starts from the three pristine rows
        dirty = c.execute(text(f"SELECT provider FROM provider_state WHERE {NOT_PRISTINE}")).all()  # noqa: S608
        c.rollback()
    assert dirty == [], dirty
    yield e
    with e.begin() as c:  # a test that set a restriction or a marker must not leave it for the schema teardown
        c.execute(text(RESET))
    e.dispose()  # before postgres_db downgrades the schema


def live(engine, cap: Capability = CAP, **over) -> CapabilityRequestGate:
    kwargs = dict(deadline_s=30.0)
    kwargs.update(over)
    return CapabilityRequestGate(engine, cap, policy(cap), EXPECTED, **kwargs)  # type: ignore[arg-type]


def prepare(engine, cap: Capability = CAP, **over) -> None:
    seed(engine, cap)
    activate(engine, ref(cap, **over))


def state(engine, cap: Capability = CAP):
    return sql(engine, "SELECT manual_block, ban_until, cooldown_until, strikes, in_flight_holder, in_flight_epoch, "
                       "in_flight_until, updated_at FROM provider_state WHERE provider = :n", n=STATE_OF[cap])[0]


def marker(engine, cap: Capability = CAP):
    return sql(engine, "SELECT in_flight_holder, in_flight_epoch, in_flight_until FROM provider_state "
                       "WHERE provider = :n", n=STATE_OF[cap])[0]


def others(engine, cap: Capability = CAP):
    return sql(engine, "SELECT * FROM provider_state WHERE provider <> :n ORDER BY provider", n=STATE_OF[cap])


def test_pg_a_valid_check_commits_the_marker_and_writes_nothing_else(engine):
    prepare(engine)
    before_others = others(engine)
    gate = live(engine, holder_id=HOLDER)
    assert gate.check(PATH) is None
    holder, epoch, until = marker(engine)
    assert (holder, epoch) == (HOLDER, 1)
    (clock,) = sql(engine, "SELECT clock_timestamp()")[0]
    assert timedelta(seconds=0) < until - clock <= TTL + timedelta(seconds=1)
    manual, ban, cooldown, strikes, *_ = state(engine)
    assert (manual, ban, cooldown, strikes) == (False, None, None, 0)
    assert others(engine) == before_others  # another capability's row was never touched


def test_pg_a_second_check_renews_the_same_marker(engine):
    prepare(engine)
    gate = live(engine, holder_id=HOLDER)
    gate.check(PATH)
    first = marker(engine)
    gate.check(PATH)
    second = marker(engine)
    assert second[:2] == first[:2] == (HOLDER, 1) and second[2] > first[2]


def test_pg_a_foreign_live_marker_refuses_and_an_expired_one_is_taken_over(engine):
    prepare(engine)
    a, b = live(engine, holder_id=HOLDER), live(engine, holder_id=OTHER)
    a.check(PATH)
    with pytest.raises(ProviderGateUnavailable) as caught:
        b.check(PATH)
    assert not isinstance(caught.value, CapabilityGateRefused) and marker(engine)[:2] == (HOLDER, 1)
    assert b.ended is False
    sql(engine, "UPDATE provider_state SET in_flight_until = clock_timestamp() - interval '1 second' "
                "WHERE provider = 'binance_spot'")
    b.check(PATH)
    assert marker(engine)[:2] == (OTHER, 2)
    with pytest.raises(SessionLost):  # a displaced session never resumes
        a.check(PATH)
    assert a.ended is True and marker(engine)[:2] == (OTHER, 2)


def test_pg_a_restart_is_a_new_holder_and_waits_out_the_old_marker(engine):
    prepare(engine)
    live(engine, holder_id=HOLDER).check(PATH)
    fresh = live(engine)
    with pytest.raises(ProviderGateUnavailable):
        fresh.check(PATH)
    sql(engine, "UPDATE provider_state SET in_flight_until = clock_timestamp() - interval '1 second' "
                "WHERE provider = 'binance_spot'")
    fresh.check(PATH)
    assert marker(engine)[1] == 2


def test_pg_missing_authorization_refuses_and_creates_no_marker(engine):
    seed(engine)
    with pytest.raises(CapabilityGateRefused) as caught:
        live(engine).check(PATH)
    assert caught.value.code is Code.MISSING_AUTHORIZATION and marker(engine) == (None, 0, None)


def test_pg_missing_deployment_and_wrong_deployment_refuse(engine):
    with pytest.raises(CapabilityGateRefused) as none:
        live(engine).check(PATH)
    assert none.value.code in (Code.MISSING_DEPLOYMENT, Code.MISSING_POLICY, Code.MISSING_AUTHORIZATION)
    prepare(engine)
    rotate(engine, D2)  # a new highest deployment: the authorization is bound to the old one
    with pytest.raises(CapabilityGateRefused) as caught:
        live(engine).check(PATH)
    assert caught.value.code is Code.WRONG_DEPLOYMENT and marker(engine) == (None, 0, None)


def test_pg_a_gate_for_another_deployment_identity_refuses(engine):
    prepare(engine)
    wrong = CapabilityRequestGate(engine, CAP, policy(CAP), DeploymentIdentity(D2), deadline_s=30.0)
    with pytest.raises(CapabilityGateRefused) as caught:
        wrong.check(PATH)
    assert caught.value.code is Code.WRONG_DEPLOYMENT and marker(engine) == (None, 0, None)


def test_pg_a_revoked_authorization_refuses_and_a_retry_is_verified_again(engine):
    prepare(engine)
    gate = live(engine, holder_id=HOLDER)
    gate.check(PATH)
    held = marker(engine)
    revoke_pg(engine, rev())
    with pytest.raises(CapabilityGateRefused) as caught:
        gate.check(PATH)
    assert caught.value.code is Code.REVOKED and marker(engine) == held  # not renewed and not cleared


def test_pg_an_expired_authorization_refuses(engine):
    prepare(engine, lifetime_s=1)
    assert wait_until(lambda: sql(engine, "SELECT clock_timestamp() >= expires_at FROM network_authorization")[0][0])
    with pytest.raises(CapabilityGateRefused) as caught:
        live(engine).check(PATH)
    assert caught.value.code is Code.EXPIRED and marker(engine) == (None, 0, None)


def test_pg_a_different_compiled_policy_is_a_mismatch(engine):
    prepare(engine)
    other = policy(CAP, endpoints=("/v1/one", "/v1/three"))
    gate = CapabilityRequestGate(engine, CAP, other, EXPECTED, deadline_s=30.0)
    with pytest.raises(CapabilityGateRefused) as caught:
        gate.check(PATH)
    assert caught.value.code is Code.POLICY_MISMATCH and marker(engine) == (None, 0, None)


@pytest.mark.parametrize("column, value, kind", [
    ("manual_block", "true", GeoRestricted), ("ban_until", "clock_timestamp() + interval '5 minutes'", ProviderBanned),
    ("cooldown_until", "clock_timestamp() + interval '5 minutes'", RateLimited)])
def test_pg_a_restriction_keeps_its_typed_error_and_writes_no_marker(engine, column, value, kind):
    prepare(engine)
    sql(engine, f"UPDATE provider_state SET {column} = {value} WHERE provider = 'binance_spot'")  # noqa: S608
    before = state(engine)
    with pytest.raises(kind):
        live(engine).check(PATH)
    assert state(engine) == before and marker(engine) == (None, 0, None)


def test_pg_a_restriction_on_one_capability_does_not_affect_another(engine):
    seed(engine)
    register(engine, Capability.COINGECKO_REST_METADATA)
    activate(engine, ref())
    activate(engine, ref(Capability.COINGECKO_REST_METADATA))
    sql(engine, "UPDATE provider_state SET ban_until = clock_timestamp() + interval '5 minutes' "
                "WHERE provider = 'binance_spot'")
    live(engine, Capability.COINGECKO_REST_METADATA).check(PATH)  # its own row is clear
    assert marker(engine, Capability.COINGECKO_REST_METADATA)[1] == 1
    with pytest.raises(ProviderBanned):
        live(engine).check(PATH)


@pytest.mark.parametrize("cap", CAPS)
def test_pg_each_capability_writes_only_its_own_row(engine, cap):
    seed_all(engine)
    activate(engine, ref(cap))
    before = others(engine, cap)
    live(engine, cap, holder_id=HOLDER).check(PATH)
    assert marker(engine, cap)[:2] == (HOLDER, 1) and others(engine, cap) == before


def test_pg_a_successful_check_preserves_strikes_and_restriction_history(engine):
    prepare(engine)
    sql(engine, "UPDATE provider_state SET strikes = 3, ban_until = clock_timestamp() - interval '1 minute' "
                "WHERE provider = 'binance_spot'")
    before = state(engine)
    live(engine).check(PATH)
    after = state(engine)
    assert after[:4] == before[:4] and after[4:6] != before[4:6]  # only the marker moved


def test_pg_the_legacy_gate_and_the_new_gate_share_the_binance_marker(engine):
    prepare(engine)
    old = legacy.PostgresRequestGate(engine)
    old.check("/p")  # the legacy gate performs no authorization check and holds the shared marker
    with pytest.raises(ProviderGateUnavailable) as caught:
        live(engine).check(PATH)
    assert not isinstance(caught.value, CapabilityGateRefused)
    sql(engine, RESET)
    new = live(engine, holder_id=HOLDER)
    new.check(PATH)
    with pytest.raises(ProviderGateUnavailable):
        legacy.PostgresRequestGate(engine).check("/p")


def test_pg_a_held_row_times_out_without_changing_anything(engine, monkeypatch):
    prepare(engine)
    monkeypatch.setattr(txn, "LOCK_TIMEOUT_MS", 300)
    gate = live(engine)
    before = state(engine)
    with hold(engine, "binance_spot"), pytest.raises(ProviderGateUnavailable) as caught:
        gate.check(PATH)
    hygienic(caught.value)
    assert state(engine) == before and gate.ended is False
    gate.check(PATH)  # the same session works once the row is free


def test_pg_a_slow_statement_is_cut_off_and_nothing_changes(engine, monkeypatch):
    prepare(engine)
    monkeypatch.setattr(txn, "LOCK_TIMEOUT_MS", 6000)
    monkeypatch.setattr(txn, "STATEMENT_TIMEOUT_MS", 300)
    before = state(engine)
    with hold(engine, "binance_spot"), pytest.raises(ProviderGateUnavailable) as caught:
        live(engine).check(PATH)
    hygienic(caught.value)
    assert state(engine) == before


def test_pg_a_commit_that_fails_before_persisting_ends_the_session_and_saves_no_marker(engine):
    prepare(engine)
    gate = live(engine, holder_id=HOLDER)
    with failing_commit(engine), pytest.raises(ProviderGateUnavailable) as caught:
        gate.check(PATH)
    assert "confirmed" in str(caught.value) and gate.ended is True
    assert marker(engine) == (None, 0, None)
    with pytest.raises(SessionLost):
        gate.check(PATH)  # never retried automatically
    live(engine).check(PATH)  # an explicit new session can still proceed


def test_pg_a_commit_whose_acknowledgement_is_lost_ends_the_session_and_the_marker_stays(engine):
    prepare(engine)
    gate = live(engine, holder_id=HOLDER)
    with lost_acknowledgement(engine), pytest.raises(ProviderGateUnavailable):
        gate.check(PATH)
    assert gate.ended is True and marker(engine)[:2] == (HOLDER, 1)  # saved, but this session cannot vouch for it
    with pytest.raises(ProviderGateUnavailable):
        live(engine).check(PATH)  # a new session waits out the marker


def test_pg_a_database_outage_fails_closed(postgres_db):
    bad = create_engine(make_url(postgres_db).set(port=1), connect_args={"connect_timeout": 2})
    try:
        with pytest.raises(ProviderGateUnavailable) as caught:
            live(bad).check(PATH)
        hygienic(caught.value)
        assert caught.value.request_sent is False
    finally:
        bad.dispose()


def test_pg_a_missing_provider_row_refuses_and_is_never_created(engine):
    prepare(engine)
    sql(engine, "DELETE FROM provider_state WHERE provider = 'binance_spot'")
    try:
        with pytest.raises(ProviderGateUnavailable):
            live(engine).check(PATH)
        assert sql(engine, "SELECT count(*) FROM provider_state WHERE provider = 'binance_spot'") == [(0,)]
    finally:
        sql(engine, "INSERT INTO provider_state (provider, updated_at) VALUES ('binance_spot', now())")
    assert sql(engine, "SELECT count(*) FROM provider_state") == [(3,)]


def test_pg_no_marker_is_ever_written_for_a_bad_endpoint(engine):
    prepare(engine)
    for bad in ("/v1/two", "/v1/one?x=1", ""):
        with pytest.raises(CapabilityGateRefused):
            live(engine).check(bad)
    assert marker(engine) == (None, 0, None)
