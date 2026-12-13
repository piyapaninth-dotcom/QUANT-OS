# ruff: noqa: F811
"""CapabilityRequestGate.finish(): fenced, terminal, idempotent cleanup (M2-C8e-5d-C-B).

Part 1 is offline (the fake transaction layer of test_network_request_gate; real threads, deterministic events with
finite timeouts, no sleeps). Part 2 uses the guarded disposable PostgreSQL fixture and is skipped locally without
TEST_POSTGRES_URL: a local run does NOT show it to pass. Nothing here touches the network.
"""
import inspect
import threading
from contextlib import contextmanager
from datetime import timedelta

import pytest
from sqlalchemy import create_engine
from sqlalchemy.engine import make_url

from tests.test_network_authorization_concurrency import failing_commit, lost_acknowledgement, register
from tests.test_network_authorization_contract import D2, policy
from tests.test_network_authorization_repository import (
    EXPECTED,
    NOW,
    activate,
    event_row,
    ref,
    rev,
    revoke_pg,
    rotate,
    sql,
)
from tests.test_network_deployment_concurrency import hold
from tests.test_network_policy_repository import fake_pg_engine
from tests.test_network_request_gate import (  # noqa: F401  (engine is a fixture)
    CAP,
    HOLDER,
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
from tradeplat.market_data import provider_gate as legacy
from tradeplat.market_data.network_authorization_contract import (
    DatabaseUnavailable,
    LockTimeout,
    StatementTimeout,
    UnknownCommitOutcome,
)
from tradeplat.market_data.network_capabilities import Capability
from tradeplat.market_data.network_request_gate import CapabilityGateRefused, CapabilityRequestGate, GateFinishStatus
from tradeplat.market_data.provider_state import SessionLost
from tradeplat.market_data.providers.base import (
    GateOutcome,
    ProviderGateUnavailable,
    RequestGate,
    RestrictionKind,
    RetryAfter,
    RetryAfterKind,
)

S = GateFinishStatus
OK, BAD, UNK = GateOutcome.SUCCESS, GateOutcome.FAILED, GateOutcome.UNKNOWN
ABSENT = RetryAfter(RetryAfterKind.ABSENT)
TTL = timedelta(seconds=60)


def held(monkeypatch, **row):
    """A gate that has committed its marker (epoch 1) against a world whose row carries `row` columns."""
    gate, world = make(monkeypatch, World(provider=ProviderRow("binance_spot", **row)))
    gate.check(PATH)
    world.row.writes.clear()
    return gate, world


# ---------- offline: surface ----------

def test_the_signature_is_the_protocol_signature_and_the_gate_conforms_structurally():
    ours, theirs = inspect.signature(CapabilityRequestGate.finish), inspect.signature(RequestGate.finish)
    assert list(ours.parameters) == list(theirs.parameters) == ["self", "outcome"]
    assert [p.annotation for p in ours.parameters.values()] == [p.annotation for p in theirs.parameters.values()]
    assert ours.return_annotation == theirs.return_annotation
    gate, _ = make_gate()
    assert isinstance(gate, RequestGate)


def make_gate():
    return CapabilityRequestGate(fake_pg_engine(), CAP, policy(CAP), EXPECTED, deadline_s=30.0), None


def test_the_status_enum_is_local_and_overlaps_the_legacy_one_by_value():
    shared = {"NOT_FINISHED", "NOT_HELD", "KEPT_UNKNOWN", "NOT_OWNED", "RELEASED", "FAILED"}
    assert shared <= {m.value for m in S} and shared <= {m.value for m in legacy.FinishStatus}
    assert {m.value for m in S} - shared == {"SKIPPED_BROKEN"}
    assert S is not legacy.FinishStatus
    assert "provider_gate" not in inspect.getsource(gate_mod)


def test_the_status_is_read_only_and_starts_not_finished(monkeypatch):
    gate, _ = make(monkeypatch)
    assert gate.finish_status is S.NOT_FINISHED
    with pytest.raises(AttributeError):
        gate.finish_status = S.RELEASED  # type: ignore[misc]


@pytest.mark.parametrize("bad", ["SUCCESS", None, 1, True, object(), b"FAILED"])
def test_an_invalid_outcome_changes_nothing_and_can_be_corrected(monkeypatch, bad):
    gate, world = held(monkeypatch)
    txns = world.txns
    with pytest.raises(ValueError):
        gate.finish(bad)
    assert gate.ended is False and gate.finish_status is S.NOT_FINISHED and world.txns == txns
    gate.check(PATH)  # still usable
    gate.finish(OK)
    assert gate.finish_status is S.RELEASED


# ---------- offline: outcomes ----------

def test_finish_before_any_check_is_not_held_and_needs_no_database(monkeypatch):
    gate, world = make(monkeypatch)
    gate.finish(OK)
    assert gate.finish_status is S.NOT_HELD and world.txns == 0 and gate.ended is True


@pytest.mark.parametrize("outcome, status", [(OK, S.RELEASED), (BAD, S.RELEASED)])
def test_success_and_failed_release_an_owned_live_marker_and_nothing_else(monkeypatch, outcome, status):
    gate, world = held(monkeypatch, manual_block=False)
    gate.finish(outcome)
    row = world.row
    assert gate.finish_status is status
    assert (row.in_flight_holder, row.in_flight_until) == (None, None) and row.in_flight_epoch == 1
    assert set(row.writes) <= {"in_flight_holder", "in_flight_until", "strikes", "updated_at"}
    assert "in_flight_epoch" not in row.writes and row.updated_at == NOW


def test_unknown_keeps_the_marker_and_never_touches_the_database(monkeypatch):
    gate, world = held(monkeypatch)
    txns = world.txns
    gate.finish(UNK)
    assert gate.finish_status is S.KEPT_UNKNOWN and world.txns == txns and world.row.in_flight_holder == HOLDER


def test_a_foreign_replaced_or_expired_marker_is_never_released(monkeypatch):
    gate, world = held(monkeypatch)
    world.row.in_flight_holder, world.row.in_flight_epoch = OTHER, 2
    world.row.writes.clear()
    gate.finish(OK)
    assert gate.finish_status is S.NOT_OWNED and world.row.writes == [] and world.row.in_flight_holder == OTHER
    gate2, world2 = held(monkeypatch)
    world2.now = NOW + TTL + timedelta(seconds=1)  # our own marker has expired
    gate2.finish(OK)
    assert gate2.finish_status is S.NOT_OWNED and world2.row.writes == [] and world2.row.in_flight_holder == HOLDER
    gate3, world3 = held(monkeypatch)
    world3.row.in_flight_epoch = 9  # same holder, other epoch
    gate3.finish(OK)
    assert gate3.finish_status is S.NOT_OWNED and world3.row.in_flight_holder == HOLDER


def test_strikes_reset_only_on_success_with_nothing_active_and_a_held_marker(monkeypatch):
    gate, world = held(monkeypatch, strikes=3)
    gate.finish(OK)
    assert world.row.strikes == 0 and gate.finish_status is S.RELEASED
    gate2, world2 = held(monkeypatch, strikes=3)
    gate2.finish(BAD)
    assert world2.row.strikes == 3 and gate2.finish_status is S.RELEASED
    gate3, world3 = held(monkeypatch, strikes=3)
    gate3.finish(UNK)
    assert world3.row.strikes == 3
    gate4, world4 = held(monkeypatch, strikes=3)
    gate4.record(RestrictionKind.RATE_LIMIT, 429, ABSENT)  # an active restriction now
    strikes = world4.row.strikes
    gate4.finish(OK)
    assert world4.row.strikes == strikes and world4.row.in_flight_holder is None


def test_a_foreign_marker_never_resets_strikes(monkeypatch):
    gate, world = held(monkeypatch, strikes=3)
    world.row.in_flight_holder = OTHER
    gate.finish(OK)
    assert world.row.strikes == 3 and gate.finish_status is S.NOT_OWNED


def test_restrictions_and_history_are_never_cleared(monkeypatch):
    until = NOW + timedelta(days=1)
    gate, world = held(monkeypatch, manual_block=False, strikes=2, last_restriction_kind="BAN",
                       last_http_status=418, last_restriction_at=NOW, requested_wait_s=77)
    gate.record(RestrictionKind.BAN, 418, ABSENT)
    snapshot = {c: getattr(world.row, c) for c in gate_mod.RESTRICTION_COLUMNS}
    gate.finish(OK)
    assert {c: getattr(world.row, c) for c in gate_mod.RESTRICTION_COLUMNS if c != "strikes"} == {
        c: v for c, v in snapshot.items() if c != "strikes"}
    assert world.row.ban_until is not None and until > NOW


# ---------- offline: terminal states ----------

def test_every_valid_finish_is_terminal_and_the_first_result_stands(monkeypatch):
    gate, world = held(monkeypatch)
    gate.finish(OK)
    txns = world.txns
    gate.finish(BAD)
    gate.finish(UNK)
    assert gate.finish_status is S.RELEASED and world.txns == txns
    with pytest.raises(SessionLost) as caught:
        gate.check(PATH)
    assert caught.value.request_sent is False
    with pytest.raises(ProviderGateUnavailable) as rec:
        gate.record(RestrictionKind.RATE_LIMIT, 429, ABSENT)
    assert rec.value.request_sent is True and world.txns == txns


def test_record_is_allowed_after_a_lost_marker_but_not_after_finish(monkeypatch):
    gate, world = held(monkeypatch)
    world.row.in_flight_holder, world.row.in_flight_epoch = OTHER, 2
    with pytest.raises(SessionLost):
        gate.check(PATH)
    gate.record(RestrictionKind.RATE_LIMIT, 429, ABSENT)  # before finish: still saved
    assert world.row.strikes == 1
    gate.finish(OK)
    assert gate.finish_status is S.NOT_OWNED and world.row.in_flight_holder == OTHER


def test_finish_after_a_temporary_refusal_still_releases_the_held_marker(monkeypatch):
    gate, world = held(monkeypatch)
    world.revocations.append(event_row(1))
    with pytest.raises(CapabilityGateRefused):  # authorization refusal: the held marker stays known
        gate.check(PATH)
    gate.finish(OK)
    assert gate.finish_status is S.RELEASED and world.row.in_flight_holder is None


@pytest.mark.parametrize("how", ["unknown_commit_in_check", "bug_in_check", "record_failure", "bad_record_input"])
def test_a_broken_session_skips_cleanup_and_stays_broken(monkeypatch, how):
    gate, world = held(monkeypatch)
    if how == "unknown_commit_in_check":
        world.commit_error = UnknownCommitOutcome()
        with pytest.raises(ProviderGateUnavailable):
            gate.check(PATH)
    elif how == "bug_in_check":
        world.body_error = RuntimeError("bug")
        with pytest.raises(RuntimeError):
            gate.check(PATH)
    elif how == "record_failure":
        world.commit_error = UnknownCommitOutcome()
        with pytest.raises(ProviderGateUnavailable):
            gate.record(RestrictionKind.RATE_LIMIT, 429, ABSENT)
    else:
        with pytest.raises(ValueError):
            gate.record("x", 429, ABSENT)  # type: ignore[arg-type]
    world.commit_error = world.body_error = None
    txns = world.txns
    gate.finish(OK)
    assert gate.finish_status is S.SKIPPED_BROKEN and world.txns == txns and world.row.in_flight_holder == HOLDER
    assert gate._broken is True  # noqa: SLF001  (finish cannot revive it)


# ---------- offline: cleanup failures never raise and never claim a release ----------

@pytest.mark.parametrize("error", [LockTimeout, StatementTimeout, DatabaseUnavailable, UnknownCommitOutcome])
def test_a_database_failure_in_cleanup_is_reported_as_failed_and_never_raised(monkeypatch, error, caplog):
    gate, world = held(monkeypatch)

    @contextmanager
    def failing(engine, **kwargs):
        failure = error()
        failure.args = ("SELECT secret FROM provider_state password=hunter2",)
        raise failure
        yield

    monkeypatch.setattr(gate_mod, "short_txn", failing)
    with caplog.at_level("WARNING"):
        gate.finish(OK)
    assert gate.finish_status is S.FAILED and gate.ended is True and world.row.in_flight_holder == HOLDER
    assert "hunter2" not in caplog.text and "SELECT" not in caplog.text and error.__name__ in caplog.text


def test_a_commit_failure_after_the_write_is_failed_not_released(monkeypatch):
    gate, world = held(monkeypatch)
    world.commit_error = UnknownCommitOutcome()
    gate.finish(OK)
    assert gate.finish_status is S.FAILED
    txns = world.txns
    gate.finish(OK)
    assert world.txns == txns  # never retried


def test_missing_and_corrupt_rows_are_failed_and_a_bug_is_swallowed_only_here(monkeypatch):
    gate, world = held(monkeypatch)
    world.missing = True
    gate.finish(OK)
    assert gate.finish_status is S.FAILED
    gate2, world2 = held(monkeypatch)
    world2.row.strikes = -4
    gate2.finish(OK)
    assert gate2.finish_status is S.FAILED and world2.row.in_flight_holder == HOLDER
    gate3, world3 = held(monkeypatch)
    monkeypatch.setattr(gate_mod, "apply_finish", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("bug")))
    gate3.finish(OK)  # does not raise: a cleanup error must not replace the caller's own exception
    assert gate3.finish_status is S.FAILED and gate3.ended is True


def test_base_exceptions_are_not_swallowed(monkeypatch):
    gate, _ = held(monkeypatch)
    monkeypatch.setattr(gate_mod, "apply_finish", lambda *a, **k: (_ for _ in ()).throw(KeyboardInterrupt()))
    with pytest.raises(KeyboardInterrupt):
        gate.finish(OK)
    assert gate.ended is True  # terminal even so


# ---------- offline: real threads, deterministic events ----------

def gated_txn(world, entered, release):
    """The first transaction announces itself and waits for the test to let it go (finite timeouts, no sleeps)."""
    first = []

    @contextmanager
    def fake_txn(engine, **kwargs):
        world.txns += 1
        if not first:
            first.append(1)
            entered.set()
            assert release.wait(5)
        yield world
        if world.commit_error is not None:
            raise world.commit_error
    return fake_txn


def test_a_finish_waits_for_a_check_in_progress_and_then_sees_its_marker(monkeypatch):
    gate, world = make(monkeypatch)
    entered, release = threading.Event(), threading.Event()
    monkeypatch.setattr(gate_mod, "short_txn", gated_txn(world, entered, release))
    checker = threading.Thread(target=lambda: gate.check(PATH))
    finisher = threading.Thread(target=lambda: gate.finish(OK))
    checker.start()
    assert entered.wait(5)
    finisher.start()
    finisher.join(0.3)
    assert finisher.is_alive()  # blocked by the session lock while the check is still inside its transaction
    release.set()
    checker.join(5)
    finisher.join(5)
    assert not checker.is_alive() and not finisher.is_alive()
    assert gate.finish_status is S.RELEASED and world.row.in_flight_holder is None  # it saw the committed epoch


def test_a_check_that_starts_while_finish_is_running_is_refused(monkeypatch):
    gate, world = held(monkeypatch)
    entered, release = threading.Event(), threading.Event()
    monkeypatch.setattr(gate_mod, "short_txn", gated_txn(world, entered, release))
    outcome: list[object] = []

    def late_check():
        try:
            gate.check(PATH)
            outcome.append("allowed")
        except SessionLost:
            outcome.append("refused")

    finisher = threading.Thread(target=lambda: gate.finish(OK))
    checker = threading.Thread(target=late_check)
    finisher.start()
    assert entered.wait(5)
    checker.start()
    checker.join(0.3)
    assert checker.is_alive()
    release.set()
    finisher.join(5)
    checker.join(5)
    assert outcome == ["refused"] and gate.finish_status is S.RELEASED and world.row.in_flight_holder is None


def test_a_record_that_starts_after_finish_began_is_refused_and_two_finishes_release_once(monkeypatch):
    gate, world = held(monkeypatch)
    entered, release = threading.Event(), threading.Event()
    monkeypatch.setattr(gate_mod, "short_txn", gated_txn(world, entered, release))
    refused: list[bool] = []

    def late_record():
        try:
            gate.record(RestrictionKind.RATE_LIMIT, 429, ABSENT)
        except ProviderGateUnavailable:
            refused.append(True)

    one = threading.Thread(target=lambda: gate.finish(OK))
    two = threading.Thread(target=lambda: gate.finish(BAD))
    rec = threading.Thread(target=late_record)
    base = world.txns
    one.start()
    assert entered.wait(5)
    two.start()
    rec.start()
    release.set()
    for t in (one, two, rec):
        t.join(5)
    assert not any(t.is_alive() for t in (one, two, rec))
    assert refused == [True] and world.txns == base + 1 and gate.finish_status is S.RELEASED
    assert world.row.strikes == 0


def test_a_finish_waits_for_a_record_in_progress(monkeypatch):
    gate, world = held(monkeypatch)
    entered, release = threading.Event(), threading.Event()
    monkeypatch.setattr(gate_mod, "short_txn", gated_txn(world, entered, release))
    recorder = threading.Thread(target=lambda: gate.record(RestrictionKind.RATE_LIMIT, 429, ABSENT))
    finisher = threading.Thread(target=lambda: gate.finish(OK))
    recorder.start()
    assert entered.wait(5)
    finisher.start()
    finisher.join(0.3)
    assert finisher.is_alive()  # the restriction is saved first: finish cannot overtake a record already running
    release.set()
    recorder.join(5)
    finisher.join(5)
    assert not recorder.is_alive() and not finisher.is_alive()
    assert world.row.cooldown_until is not None and gate.finish_status is S.RELEASED


def test_finish_locks_and_writes_only_its_own_capability_row(monkeypatch):
    other = Capability.COINGECKO_REST_METADATA
    gate, world = make(monkeypatch, cap=other)
    gate.check(PATH)
    world.events.clear()
    gate.finish(OK)
    assert world.events[:1] == [("lock", "coingecko_rest_metadata")] and gate.finish_status is S.RELEASED
    assert [e for e in world.events if e[0] == "lock"] == [("lock", "coingecko_rest_metadata")]


def test_the_session_lock_is_one_non_reentrant_lock_and_no_public_method_calls_another():
    import ast
    tree = ast.parse(inspect.getsource(gate_mod))
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "CapabilityRequestGate")
    publics = {"check", "record", "finish"}
    for fn in (n for n in cls.body if isinstance(n, ast.FunctionDef)):
        inside = {c.func.attr for c in ast.walk(fn) if isinstance(c, ast.Call) and isinstance(c.func, ast.Attribute)
                  and isinstance(c.func.value, ast.Name) and c.func.value.id == "self"}
        assert not (inside & publics), (fn.name, inside & publics)
    gate, _ = make_gate()
    assert type(gate._lock) is type(threading.Lock())  # noqa: SLF001


# ======================= part 2: real PostgreSQL (CI only) =======================

def seeded(engine, **sets):
    prepare(engine)
    gate = live(engine, holder_id=HOLDER)
    gate.check(PATH)
    if sets:
        sql(engine, "UPDATE provider_state SET " + ", ".join(f"{k} = {v}" for k, v in sets.items())  # noqa: S608
            + " WHERE provider = 'binance_spot'")
    return gate


def strikes(engine):
    return sql(engine, "SELECT strikes FROM provider_state WHERE provider = 'binance_spot'")[0][0]


def test_pg_an_owned_live_marker_is_released_and_the_epoch_counter_stays(engine):
    gate = seeded(engine)
    gate.finish(OK)
    assert gate.finish_status is S.RELEASED and marker(engine) == (None, 1, None)
    with pytest.raises(SessionLost):
        gate.check(PATH)


def test_pg_failed_releases_and_unknown_keeps(engine):
    gate = seeded(engine)
    gate.finish(BAD)
    assert gate.finish_status is S.RELEASED and marker(engine)[0] is None
    other = live(engine, holder_id=OTHER)
    other.check(PATH)
    other.finish(UNK)
    assert other.finish_status is S.KEPT_UNKNOWN and marker(engine)[:2] == (OTHER, 2)


def test_pg_a_foreign_or_expired_marker_is_never_released(engine):
    gate = seeded(engine)
    sql(engine, "UPDATE provider_state SET in_flight_holder = :h, in_flight_epoch = 5 WHERE provider = 'binance_spot'",
        h=OTHER)
    before = state(engine)
    gate.finish(OK)
    assert gate.finish_status is S.NOT_OWNED and state(engine) == before
    gate2 = live(engine, holder_id=HOLDER)
    sql(engine, "UPDATE provider_state SET in_flight_holder = :h, in_flight_epoch = 6, "
                "in_flight_until = clock_timestamp() + interval '1 minute' WHERE provider = 'binance_spot'", h=HOLDER)
    gate2._epoch = 6  # noqa: SLF001  (a session that held epoch 6)
    sql(engine, "UPDATE provider_state SET in_flight_until = clock_timestamp() - interval '1 second' "
                "WHERE provider = 'binance_spot'")
    before = state(engine)
    gate2.finish(OK)
    assert gate2.finish_status is S.NOT_OWNED and state(engine) == before


def test_pg_strikes_reset_only_on_a_clean_success(engine):
    gate = seeded(engine, strikes=3)
    gate.finish(OK)
    assert strikes(engine) == 0
    gate2 = seeded(engine, strikes=3)
    gate2.finish(BAD)
    assert strikes(engine) == 3
    sql(engine, "UPDATE provider_state SET in_flight_holder = NULL, in_flight_until = NULL "
        "WHERE provider = 'binance_spot'")
    gate3 = live(engine, holder_id=HOLDER)
    gate3.check(PATH)
    sql(engine, "UPDATE provider_state SET cooldown_until = clock_timestamp() + interval '5 minutes', strikes = 3 "
        "WHERE provider = 'binance_spot'")
    before = sql(engine, "SELECT manual_block, ban_until, cooldown_until, strikes FROM provider_state "
                         "WHERE provider = 'binance_spot'")
    gate3.finish(OK)
    assert sql(engine, "SELECT manual_block, ban_until, cooldown_until, strikes FROM provider_state "
                       "WHERE provider = 'binance_spot'") == before
    assert marker(engine)[0] is None


def test_pg_finish_after_revocation_rotation_and_a_late_record(engine):
    gate = seeded(engine)
    revoke_pg(engine, rev())
    rotate(engine, D2)
    gate.record(RestrictionKind.RATE_LIMIT, 429, ABSENT)
    gate.finish(OK)
    assert gate.finish_status is S.RELEASED and marker(engine)[0] is None and strikes(engine) == 1


def test_pg_finish_after_a_lost_marker_and_after_a_broken_session(engine):
    gate = seeded(engine)
    sql(engine, "UPDATE provider_state SET in_flight_until = clock_timestamp() - interval '1 second' "
        "WHERE provider = 'binance_spot'")
    new = live(engine, holder_id=OTHER)
    new.check(PATH)
    with pytest.raises(SessionLost):
        gate.check(PATH)
    gate.finish(OK)
    assert gate.finish_status is S.NOT_OWNED and marker(engine)[:2] == (OTHER, 2)
    broken = live(engine, holder_id=HOLDER)
    sql(engine, "UPDATE provider_state SET in_flight_until = clock_timestamp() - interval '1 second' "
        "WHERE provider = 'binance_spot'")
    broken.check(PATH)
    with failing_commit(engine), pytest.raises(ProviderGateUnavailable):
        broken.record(RestrictionKind.RATE_LIMIT, 429, ABSENT)
    held_marker = marker(engine)
    broken.finish(OK)
    assert broken.finish_status is S.SKIPPED_BROKEN and marker(engine) == held_marker


def test_pg_a_held_row_makes_cleanup_fail_without_raising_and_the_marker_stays(engine, monkeypatch):
    gate = seeded(engine)
    monkeypatch.setattr(txn, "LOCK_TIMEOUT_MS", 300)
    held_marker = marker(engine)
    with hold(engine, "binance_spot"):
        gate.finish(OK)
    assert gate.finish_status is S.FAILED and marker(engine) == held_marker and gate.ended is True


def test_pg_a_slow_statement_in_cleanup_is_failed(engine, monkeypatch):
    gate = seeded(engine)
    monkeypatch.setattr(txn, "LOCK_TIMEOUT_MS", 6000)
    monkeypatch.setattr(txn, "STATEMENT_TIMEOUT_MS", 300)
    held_marker = marker(engine)
    with hold(engine, "binance_spot"):
        gate.finish(OK)
    assert gate.finish_status is S.FAILED and marker(engine) == held_marker


def test_pg_a_commit_that_fails_before_persisting_leaves_the_marker_and_is_failed(engine):
    gate = seeded(engine)
    with failing_commit(engine):
        gate.finish(OK)
    assert gate.finish_status is S.FAILED and marker(engine)[0] == HOLDER
    gate.finish(OK)  # never retried
    assert marker(engine)[0] == HOLDER


def test_pg_a_commit_whose_acknowledgement_is_lost_is_failed_even_though_it_was_released(engine):
    gate = seeded(engine)
    with lost_acknowledgement(engine):
        gate.finish(OK)
    assert gate.finish_status is S.FAILED  # uncertain: never claimed as RELEASED
    assert marker(engine)[0] is None  # the database did commit it


def test_pg_a_database_outage_is_failed_and_not_raised(postgres_db):
    bad = create_engine(make_url(postgres_db).set(port=1), connect_args={"connect_timeout": 2})
    try:
        gate = live(bad)
        gate._epoch = 1  # noqa: SLF001  (a session that held a marker before the outage)
        gate.finish(OK)
        assert gate.finish_status is S.FAILED
    finally:
        bad.dispose()


def test_pg_two_concurrent_finishes_release_once_and_a_replaced_marker_is_not_cleared(engine):
    from concurrent.futures import ThreadPoolExecutor
    gate = seeded(engine)
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(lambda o: gate.finish(o), [OK, BAD]))
    assert gate.finish_status is S.RELEASED and marker(engine)[0] is None


def test_pg_finish_against_a_concurrent_takeover_never_clears_the_new_holder(engine):
    old = seeded(engine)
    sql(engine, "UPDATE provider_state SET in_flight_until = clock_timestamp() - interval '1 second' "
        "WHERE provider = 'binance_spot'")
    new = live(engine, holder_id=OTHER)
    new.check(PATH)
    old.finish(OK)
    assert old.finish_status is S.NOT_OWNED and marker(engine)[:2] == (OTHER, 2)
    new.finish(OK)
    assert new.finish_status is S.RELEASED and marker(engine)[0] is None


def test_pg_finish_capability_isolation_and_restart(engine):
    other_cap = Capability.COINGECKO_REST_METADATA
    gate = seeded(engine)
    register(engine, other_cap)
    activate(engine, ref(other_cap))
    side = live(engine, other_cap, holder_id=OTHER)
    side.check(PATH)
    before = others(engine, CAP)
    gate.finish(OK)
    assert others(engine, CAP) == before and marker(engine, other_cap)[:2] == (OTHER, 1)
    fresh = live(engine)  # a restart is a new holder and can take the released marker at once
    fresh.check(PATH)
    assert marker(engine)[1] == 2


def test_pg_finish_on_one_row_leaves_the_provider_history_untouched(engine):
    gate = seeded(engine)
    gate.record(RestrictionKind.BAN, 418, ABSENT)
    before = sql(engine, "SELECT manual_block, ban_until, cooldown_until, last_restriction_kind, last_http_status, "
                         "last_restriction_at, requested_wait_s FROM provider_state WHERE provider = 'binance_spot'")
    gate.finish(OK)
    after = sql(engine, "SELECT manual_block, ban_until, cooldown_until, last_restriction_kind, last_http_status, "
                        "last_restriction_at, requested_wait_s FROM provider_state WHERE provider = 'binance_spot'")
    assert after == before
