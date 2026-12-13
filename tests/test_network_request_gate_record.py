# ruff: noqa: F811
"""CapabilityRequestGate.record(): persisting an observed provider restriction (M2-C8e-5d-B).

Part 1 is offline (the fake transaction layer of test_network_request_gate; no connection is made). Part 2 uses the
guarded disposable PostgreSQL fixture and is skipped locally without TEST_POSTGRES_URL: a local run does NOT show it to
pass. Nothing here touches the network.
"""
import inspect
from contextlib import contextmanager
from datetime import timedelta

import pytest
from sqlalchemy import create_engine
from sqlalchemy.engine import make_url

from tests.test_network_authorization_concurrency import failing_commit, lost_acknowledgement, register
from tests.test_network_authorization_contract import D2
from tests.test_network_authorization_repository import (
    NOW,
    STATE_OF,
    activate,
    auth_row,
    event_row,
    ref,
    rev,
    revoke_pg,
    rotate,
    sql,
)
from tests.test_network_deployment_concurrency import hold, hygienic
from tests.test_network_request_gate import (  # noqa: F401  (engine is a fixture)
    CAP,
    HOLDER,
    MARKER,
    OTHER,
    PATH,
    ProviderRow,
    World,
    engine,
    live,
    make,
    marker,
    others,
    prepare,
    state,
)
from tradeplat.market_data import _network_repository_txn as txn
from tradeplat.market_data import network_request_gate as gate_mod
from tradeplat.market_data import provider_state as policy
from tradeplat.market_data.network_authorization_contract import (
    DatabaseUnavailable,
    InternalSchemaMismatch,
    LockTimeout,
    StatementTimeout,
    UnknownCommitOutcome,
)
from tradeplat.market_data.network_capabilities import Capability
from tradeplat.market_data.network_request_gate import RESTRICTION_COLUMNS, CapabilityGateRefused, CapabilityRequestGate
from tradeplat.market_data.provider_state import SessionLost
from tradeplat.market_data.providers.base import (
    GeoRestricted,
    ProviderBanned,
    ProviderGateUnavailable,
    RateLimited,
    RequestGate,
    RestrictionKind,
    RetryAfter,
    RetryAfterKind,
)

ABSENT = RetryAfter(RetryAfterKind.ABSENT)
UNREADABLE = RetryAfter(RetryAfterKind.UNREADABLE)
RATE, BAN, GEO = RestrictionKind.RATE_LIMIT, RestrictionKind.BAN, RestrictionKind.GEO


def valid(seconds: int) -> RetryAfter:
    return RetryAfter(RetryAfterKind.VALID, seconds)


def minutes(n: float) -> timedelta:
    return timedelta(minutes=n)


# ---------- offline ----------

def test_the_signature_is_the_request_gate_protocol_signature():
    ours = inspect.signature(CapabilityRequestGate.record)
    theirs = inspect.signature(RequestGate.record)
    assert list(ours.parameters) == list(theirs.parameters) == ["self", "kind", "http_status", "retry_after"]
    assert ours.return_annotation == theirs.return_annotation
    assert [p.annotation for p in ours.parameters.values()] == [p.annotation for p in theirs.parameters.values()]


def test_the_status_map_and_the_column_list_are_pinned():
    assert gate_mod._STATUS_OF == policy._STATUS_OF  # noqa: SLF001
    assert not [c for c in RESTRICTION_COLUMNS if c.startswith("in_flight")]
    assert RESTRICTION_COLUMNS == ("manual_block", "ban_until", "cooldown_until", "strikes", "last_restriction_kind",
                                   "last_http_status", "last_restriction_at", "requested_wait_s")


@pytest.mark.parametrize("args", [
    ("RATE_LIMIT", 429, ABSENT), (None, 429, ABSENT), (RATE, 418, ABSENT), (BAN, 429, ABSENT), (GEO, 429, ABSENT),
    (RATE, "429", ABSENT), (RATE, 429.0, ABSENT), (RATE, True, ABSENT), (RATE, None, ABSENT), (RATE, 429, None),
    (RATE, 429, "5"), (RATE, 429, RetryAfter(RetryAfterKind.VALID)), (RATE, 429, valid(0)), (RATE, 429, valid(-1)),
    (RATE, 429, valid(10**9)), (RATE, 429, valid(True)),
    (RATE, 429, RetryAfter(RetryAfterKind.ABSENT, 5)), (RATE, 429, RetryAfter(RetryAfterKind.UNREADABLE, 5)),
    (RATE, 429, RetryAfter("VALID", 5))])
def test_invalid_input_is_refused_before_any_database_access_and_breaks_the_session(monkeypatch, args):
    gate, world = make(monkeypatch)
    with pytest.raises(ValueError):
        gate.record(*args)
    assert world.txns == 0 and world.events == [] and world.row.writes == []
    assert gate.ended is True
    with pytest.raises(ProviderGateUnavailable) as caught:
        gate.record(RATE, 429, ABSENT)
    assert caught.value.request_sent is True and world.txns == 0


def test_a_429_before_any_check_persists_a_cooldown_and_writes_only_restriction_columns(monkeypatch):
    gate, world = make(monkeypatch)
    assert gate.record(RATE, 429, ABSENT) is None
    row = world.row
    assert row.cooldown_until == NOW + minutes(1) and row.strikes == 1 and row.ban_until is None
    assert (row.last_restriction_kind, row.last_http_status, row.last_restriction_at) == ("RATE_LIMIT", 429, NOW)
    assert row.manual_block is False and row.updated_at == NOW
    assert set(row.writes) <= set(RESTRICTION_COLUMNS) | {"updated_at"}
    assert not [w for w in row.writes if w.startswith("in_flight")]
    assert world.events == [("lock", "binance_spot"), ("clock",)]  # no authorization, deployment or policy was read
    assert gate.ended is False and world.txns == 1


@pytest.mark.parametrize("kind, status, column, wait", [(BAN, 418, "ban_until", 120)])
def test_a_418_persists_a_ban(monkeypatch, kind, status, column, wait):
    gate, world = make(monkeypatch)
    gate.record(kind, status, ABSENT)
    assert getattr(world.row, column) == NOW + timedelta(seconds=wait) and world.row.strikes == 1


def test_a_451_persists_a_manual_block_and_is_not_a_strike(monkeypatch):
    gate, world = make(monkeypatch)
    gate.record(GEO, 451, ABSENT)
    # exactly what changed, nothing else: unchanged columns are not rewritten
    assert sorted(world.row.writes) == sorted(["manual_block", "last_restriction_kind", "last_http_status",
                                               "last_restriction_at", "updated_at"])
    assert world.row.manual_block is True and world.row.strikes == 0 and world.row.last_http_status == 451


def test_a_valid_retry_after_is_used_and_an_unreadable_one_gets_the_policy_floor(monkeypatch):
    gate, world = make(monkeypatch)
    gate.record(RATE, 429, valid(600))
    assert world.row.cooldown_until == NOW + minutes(10)
    gate2, world2 = make(monkeypatch)
    gate2.record(RATE, 429, UNREADABLE)
    assert world2.row.cooldown_until > NOW + minutes(1)


def test_a_wait_above_seven_days_becomes_a_manual_block_with_the_requested_wait(monkeypatch):
    gate, world = make(monkeypatch)
    gate.record(RATE, 429, valid(8 * 24 * 3600))
    assert world.row.manual_block is True and world.row.requested_wait_s == 8 * 24 * 3600


def test_a_restriction_is_never_shortened_and_an_active_episode_adds_no_strike(monkeypatch):
    far = NOW + timedelta(days=1)
    row = ProviderRow("binance_spot", cooldown_until=far, ban_until=far, strikes=2)
    gate, world = make(monkeypatch, World(provider=row))
    gate.record(RATE, 429, valid(5))
    assert row.cooldown_until == far and row.ban_until == far and row.strikes == 2
    gate.record(BAN, 418, ABSENT)
    assert row.ban_until == far and row.strikes == 2


def test_a_new_episode_after_expiry_counts_another_strike(monkeypatch):
    row = ProviderRow("binance_spot", cooldown_until=NOW - timedelta(seconds=1), strikes=1)
    gate, _ = make(monkeypatch, World(provider=row))
    gate.record(RATE, 429, ABSENT)
    assert row.strikes == 2 and row.cooldown_until == NOW + minutes(2)


def test_the_marker_is_untouched_whatever_it_holds(monkeypatch):
    until = NOW - timedelta(minutes=5)
    row = ProviderRow("binance_spot", in_flight_holder=OTHER, in_flight_epoch=7, in_flight_until=until)
    gate, _ = make(monkeypatch, World(provider=row))
    gate.record(RATE, 429, ABSENT)
    assert (row.in_flight_holder, row.in_flight_epoch, row.in_flight_until) == (OTHER, 7, until)
    live_row = ProviderRow("binance_spot", in_flight_holder=OTHER, in_flight_epoch=7,
                           in_flight_until=NOW + minutes(5))
    gate2, _ = make(monkeypatch, World(provider=live_row))
    gate2.record(BAN, 418, ABSENT)
    assert (live_row.in_flight_holder, live_row.in_flight_epoch) == (OTHER, 7)


@pytest.mark.parametrize("build_world", [
    lambda: World(revocations=[event_row(1)]), lambda: World(auths=[]), lambda: World(deps=[]),
    lambda: World(auths=[auth_row(1, expires_at=NOW - timedelta(seconds=1),
                                  not_before=NOW - timedelta(hours=1, seconds=1))])])
def test_a_restriction_is_saved_without_a_valid_authorization(monkeypatch, build_world):
    gate, world = make(monkeypatch, build_world())
    gate.record(RATE, 429, ABSENT)
    assert world.row.strikes == 1 and [e[0] for e in world.events] == ["lock", "clock"]


def test_record_is_allowed_after_a_temporary_refusal_after_a_lost_marker_and_after_revocation(monkeypatch):
    gate, world = make(monkeypatch)
    gate.check(PATH)
    world.row.in_flight_holder, world.row.in_flight_epoch = OTHER, 2  # displaced
    with pytest.raises(SessionLost):
        gate.check(PATH)
    assert gate.ended is True
    world.revocations.append(event_row(1))
    gate.record(RATE, 429, ABSENT)  # the late reply of the request that was already sent
    assert world.row.strikes == 1 and (world.row.in_flight_holder, world.row.in_flight_epoch) == (OTHER, 2)
    again, w2 = make(monkeypatch, World(revocations=[event_row(1)]))
    with pytest.raises(CapabilityGateRefused):
        again.check(PATH)
    again.record(RATE, 429, ABSENT)
    assert w2.row.strikes == 1


def test_a_restriction_changes_only_its_own_capability_row(monkeypatch):
    other = Capability.COINGECKO_REST_METADATA
    gate, world = make(monkeypatch, cap=other)
    gate.record(RATE, 429, ABSENT)
    assert world.events[0] == ("lock", STATE_OF[other]) and STATE_OF[other] != "binance_spot"
    assert [e for e in world.events if e[0] == "lock"] == [("lock", "coingecko_rest_metadata")]


@pytest.mark.parametrize("error", [LockTimeout, StatementTimeout, DatabaseUnavailable, InternalSchemaMismatch])
def test_a_database_failure_breaks_the_session_with_a_fixed_error(monkeypatch, error):
    gate, world = make(monkeypatch)

    @contextmanager
    def failing(engine, **kwargs):
        failure = error()
        failure.args = ("SELECT secret FROM provider_state password=hunter2",)
        raise failure
        yield

    monkeypatch.setattr(gate_mod, "short_txn", failing)
    with pytest.raises(ProviderGateUnavailable) as caught:
        gate.record(RATE, 429, ABSENT)
    err = caught.value
    assert err.request_sent is True and err.__cause__ is None and not isinstance(err, CapabilityGateRefused)
    assert "hunter2" not in str(err) + repr(err)
    hygienic(err)
    assert gate.ended is True
    with pytest.raises(ProviderGateUnavailable):
        gate.record(RATE, 429, ABSENT)  # never retried by this session
    with pytest.raises(SessionLost):
        gate.check(PATH)


def test_an_unknown_commit_is_not_retried_and_breaks_the_session(monkeypatch):
    gate, world = make(monkeypatch)
    world.commit_error = UnknownCommitOutcome()
    with pytest.raises(ProviderGateUnavailable) as caught:
        gate.record(RATE, 429, ABSENT)
    assert caught.value.request_sent is True and "confirmed" in str(caught.value) and world.txns == 1
    with pytest.raises(ProviderGateUnavailable):
        gate.record(RATE, 429, ABSENT)
    assert world.txns == 1


def test_a_missing_or_corrupt_provider_row_breaks_the_session(monkeypatch):
    gate, world = make(monkeypatch, World(missing=True))
    with pytest.raises(ProviderGateUnavailable):
        gate.record(RATE, 429, ABSENT)
    assert gate.ended is True and world.row.writes == []
    for bad in (dict(strikes=-1), dict(strikes=True), dict(last_restriction_kind="NOPE"), dict(requested_wait_s=1.5),
                dict(last_http_status="429"), dict(last_restriction_at="yesterday")):
        gate2, w2 = make(monkeypatch, World(provider=ProviderRow("binance_spot", **bad)))
        with pytest.raises(ProviderGateUnavailable) as caught:
            gate2.record(RATE, 429, ABSENT)
        assert "unreadable" in str(caught.value) and w2.row.writes == [] and gate2.ended is True, bad


def test_a_programming_error_propagates_and_breaks_the_session(monkeypatch):
    gate, world = make(monkeypatch)
    monkeypatch.setattr(gate_mod, "record_restriction", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("bug")))
    with pytest.raises(RuntimeError):
        gate.record(RATE, 429, ABSENT)
    assert gate.ended is True and world.row.writes == []
    with pytest.raises(ProviderGateUnavailable):
        gate.record(RATE, 429, ABSENT)


def test_a_broken_check_session_refuses_record(monkeypatch):
    gate, world = make(monkeypatch)
    world.commit_error = UnknownCommitOutcome()
    with pytest.raises(ProviderGateUnavailable):
        gate.check(PATH)
    world.commit_error = None
    writes, txns = list(world.row.writes), world.txns  # the fake world does not roll back the check's own writes
    with pytest.raises(ProviderGateUnavailable) as caught:
        gate.record(RATE, 429, ABSENT)
    assert caught.value.request_sent is True and "broken" in str(caught.value)
    assert world.row.writes == writes and world.txns == txns
    gate2, w2 = make(monkeypatch)
    w2.body_error = RuntimeError("bug")
    with pytest.raises(RuntimeError):
        gate2.check(PATH)
    with pytest.raises(ProviderGateUnavailable):
        gate2.record(RATE, 429, ABSENT)


def test_a_restriction_blocks_the_next_check_with_its_typed_error(monkeypatch):
    gate, world = make(monkeypatch)
    gate.record(RATE, 429, ABSENT)
    again, _ = make(monkeypatch, world, holder=OTHER)
    with pytest.raises(RateLimited):
        again.check(PATH)
    world.row.cooldown_until = None
    gate.record(BAN, 418, ABSENT)
    with pytest.raises(ProviderBanned):
        again.check(PATH)
    gate.record(GEO, 451, ABSENT)
    with pytest.raises(GeoRestricted):
        again.check(PATH)


def test_record_uses_the_database_clock_and_no_python_clock():
    import ast
    src = inspect.getsource(CapabilityRequestGate)
    calls = {n.func.attr for n in ast.walk(ast.parse("class _:\n" + "\n".join("    " + x for x in src.splitlines())))
             if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)}
    assert not calls & {"now", "utcnow", "time", "monotonic", "sleep"}


# ======================= part 2: real PostgreSQL (CI only) =======================

def restriction(engine, cap: Capability = CAP):
    return sql(engine, "SELECT manual_block, ban_until, cooldown_until, strikes, last_restriction_kind, "
                       "last_http_status, last_restriction_at, requested_wait_s FROM provider_state "
                       "WHERE provider = :n", n=STATE_OF[cap])[0]


def test_pg_a_429_persists_a_cooldown_and_leaves_the_marker_byte_identical(engine):
    prepare(engine)
    gate = live(engine, holder_id=HOLDER)
    gate.check(PATH)
    held = marker(engine)
    gate.record(RATE, 429, valid(90))
    manual, ban, cooldown, strikes, kind, status, at, wait = restriction(engine)
    (clock,) = sql(engine, "SELECT clock_timestamp()")[0]
    assert (manual, ban, strikes, kind, status, wait) == (False, None, 1, "RATE_LIMIT", 429, None)
    assert timedelta(seconds=60) < cooldown - clock <= timedelta(seconds=90) and at <= clock
    assert marker(engine) == held and gate.ended is False


def test_pg_a_418_persists_a_ban_and_a_451_a_manual_block(engine):
    prepare(engine)
    live(engine).record(BAN, 418, ABSENT)
    manual, ban, *_ = restriction(engine)
    assert manual is False and ban is not None
    live(engine).record(GEO, 451, ABSENT)
    assert restriction(engine)[0] is True


def test_pg_strikes_count_episodes_and_a_restriction_never_shortens(engine):
    prepare(engine)
    gate = live(engine)
    gate.record(RATE, 429, valid(3600))
    first = restriction(engine)
    gate.record(RATE, 429, valid(5))  # still active: no new strike, no shorter wait
    second = restriction(engine)
    assert second[2] == first[2] and second[3] == first[3] == 1
    sql(engine, "UPDATE provider_state SET cooldown_until = clock_timestamp() - interval '1 second' "
                "WHERE provider = 'binance_spot'")
    gate.record(RATE, 429, ABSENT)
    assert restriction(engine)[3] == 2


def test_pg_a_long_wait_and_an_unreadable_retry_after(engine):
    prepare(engine)
    live(engine).record(RATE, 429, UNREADABLE)
    assert restriction(engine)[2] is not None and restriction(engine)[0] is False
    live(engine).record(RATE, 429, valid(8 * 24 * 3600))
    manual, _, _, _, _, _, _, wait = restriction(engine)
    assert manual is True and wait == 8 * 24 * 3600


def test_pg_record_works_after_revocation_rotation_and_without_any_marker(engine):
    prepare(engine)
    revoke_pg(engine, rev())
    live(engine).record(RATE, 429, ABSENT)
    assert restriction(engine)[3] == 1 and marker(engine) == (None, 0, None)
    rotate(engine, D2)
    live(engine).record(BAN, 418, ABSENT)
    assert restriction(engine)[1] is not None


def test_pg_record_after_a_marker_takeover_leaves_the_new_holders_marker(engine):
    prepare(engine)
    old, new = live(engine, holder_id=HOLDER), live(engine, holder_id=OTHER)
    old.check(PATH)
    sql(engine, "UPDATE provider_state SET in_flight_until = clock_timestamp() - interval '1 second' "
                "WHERE provider = 'binance_spot'")
    new.check(PATH)
    held = marker(engine)
    with pytest.raises(SessionLost):
        old.check(PATH)
    old.record(RATE, 429, ABSENT)  # the displaced session's late reply is still saved
    assert marker(engine) == held and restriction(engine)[3] == 1


def test_pg_a_restriction_on_one_capability_never_touches_another(engine):
    seed_cap = Capability.COINGECKO_REST_METADATA
    prepare(engine)
    register(engine, seed_cap)
    activate(engine, ref(seed_cap))
    before = others(engine, seed_cap)
    live(engine, seed_cap).record(RATE, 429, ABSENT)
    assert others(engine, seed_cap) == before and restriction(engine, seed_cap)[3] == 1
    live(engine).check(PATH)  # Binance REST is unaffected by a CoinGecko 429
    assert marker(engine)[1] == 1


def test_pg_a_held_row_times_out_and_the_session_breaks_with_nothing_saved(engine, monkeypatch):
    prepare(engine)
    monkeypatch.setattr(txn, "LOCK_TIMEOUT_MS", 300)
    gate = live(engine)
    before = state(engine)
    with hold(engine, "binance_spot"), pytest.raises(ProviderGateUnavailable) as caught:
        gate.record(RATE, 429, ABSENT)
    hygienic(caught.value)
    assert caught.value.request_sent is True and state(engine) == before and gate.ended is True
    with pytest.raises(ProviderGateUnavailable):
        gate.record(RATE, 429, ABSENT)
    assert state(engine) == before


def test_pg_a_slow_statement_is_cut_off(engine, monkeypatch):
    prepare(engine)
    monkeypatch.setattr(txn, "LOCK_TIMEOUT_MS", 6000)
    monkeypatch.setattr(txn, "STATEMENT_TIMEOUT_MS", 300)
    before = state(engine)
    with hold(engine, "binance_spot"), pytest.raises(ProviderGateUnavailable):
        live(engine).record(RATE, 429, ABSENT)
    assert state(engine) == before


def test_pg_a_commit_that_fails_before_persisting_saves_nothing_and_breaks_the_session(engine):
    prepare(engine)
    gate = live(engine)
    before = restriction(engine)
    with failing_commit(engine), pytest.raises(ProviderGateUnavailable) as caught:
        gate.record(RATE, 429, ABSENT)
    assert "confirmed" in str(caught.value) and restriction(engine) == before and gate.ended is True
    with pytest.raises(ProviderGateUnavailable):
        gate.record(RATE, 429, ABSENT)  # never retried automatically
    assert restriction(engine) == before


def test_pg_a_commit_whose_acknowledgement_is_lost_may_have_saved_and_is_never_retried(engine):
    prepare(engine)
    gate = live(engine)
    with lost_acknowledgement(engine), pytest.raises(ProviderGateUnavailable):
        gate.record(RATE, 429, ABSENT)
    assert gate.ended is True and restriction(engine)[3] == 1  # saved once, and this session never saves it again
    with pytest.raises(ProviderGateUnavailable):
        gate.record(RATE, 429, ABSENT)
    assert restriction(engine)[3] == 1


def test_pg_a_database_outage_breaks_the_session(postgres_db):
    bad = create_engine(make_url(postgres_db).set(port=1), connect_args={"connect_timeout": 2})
    try:
        gate = live(bad)
        with pytest.raises(ProviderGateUnavailable) as caught:
            gate.record(RATE, 429, ABSENT)
        hygienic(caught.value)
        assert caught.value.request_sent is True and gate.ended is True
    finally:
        bad.dispose()


def test_pg_a_missing_row_breaks_the_session_and_is_never_created(engine):
    prepare(engine)
    sql(engine, "DELETE FROM provider_state WHERE provider = 'binance_spot'")
    try:
        gate = live(engine)
        with pytest.raises(ProviderGateUnavailable):
            gate.record(RATE, 429, ABSENT)
        assert gate.ended is True
        assert sql(engine, "SELECT count(*) FROM provider_state WHERE provider = 'binance_spot'") == [(0,)]
    finally:
        sql(engine, "INSERT INTO provider_state (provider, updated_at) VALUES ('binance_spot', now())")
    assert sql(engine, "SELECT count(*) FROM provider_state") == [(3,)]


def test_pg_two_concurrent_records_both_apply_in_order(engine):
    from concurrent.futures import ThreadPoolExecutor
    prepare(engine)
    gates = [live(engine) for _ in range(4)]
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(lambda g: g.record(RATE, 429, valid(600)), gates))
    assert restriction(engine)[3] == 1  # one episode: the later records saw it active and added no strike
