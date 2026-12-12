"""The PostgreSQL request gate (D-020 S6a).

Part 1 needs no database: constructor rules, and every failure path driven through a fake transaction layer.
Part 2 uses the `postgres_db` fixture and REAL connections: skipped locally without TEST_POSTGRES_URL (they are NOT
shown to pass by a local run) and required in CI. Nothing here touches the configured database.
"""
import logging
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import create_engine, event, text
from sqlalchemy.exc import OperationalError

from tradeplat.core.config import ROOT
from tradeplat.market_data import provider_gate as pg
from tradeplat.market_data.provider_gate import CommitUnknown, PostgresRequestGate
from tradeplat.market_data.provider_state import ProviderState, SessionLost, require_state
from tradeplat.market_data.providers.base import (
    GateOutcome,
    GeoRestricted,
    ProviderBanned,
    ProviderGateUnavailable,
    RateLimited,
    RequestGate,
    RestrictionKind,
    RetryAfter,
    RetryAfterKind,
)
from tradeplat.market_data.providers.binance.adapter import make_transport

T0 = datetime(2026, 12, 9, 12, 0, tzinfo=UTC)
RL, BAN, GEO = RestrictionKind.RATE_LIMIT, RestrictionKind.BAN, RestrictionKind.GEO
ABSENT = RetryAfter(RetryAfterKind.ABSENT)


def valid(n):
    return RetryAfter(RetryAfterKind.VALID, n)


def pg_engine_object():
    return create_engine("postgresql+psycopg://nobody:none@localhost/none")  # never connected to in part 1


# ===================== part 1: no database =====================

def test_the_constructor_refuses_sqlite_without_connecting():
    engine, connected = create_engine("sqlite://"), []
    event.listen(engine, "connect", lambda *args: connected.append(True))
    with pytest.raises(ProviderGateUnavailable, match="PostgreSQL") as caught:
        PostgresRequestGate(engine)
    assert caught.value.proven_unsent and connected == []


@pytest.mark.parametrize("name", ["", "other", "BINANCE_SPOT", " binance_spot", "bybit_spot", "binance_spot\n"])
def test_the_constructor_refuses_any_other_provider_name(name):
    with pytest.raises(ProviderGateUnavailable):
        PostgresRequestGate(pg_engine_object(), name)


def test_the_provider_is_checked_before_the_backend():
    with pytest.raises(ProviderGateUnavailable, match="allowed provider"):
        PostgresRequestGate(create_engine("sqlite://"), "other")


def test_the_constructor_connects_to_nothing_and_builds_a_gate():
    engine, connected = pg_engine_object(), []
    event.listen(engine, "connect", lambda *args: connected.append(True))
    gate = PostgresRequestGate(engine)
    assert isinstance(gate, RequestGate) and connected == [] and not gate.ended


def test_each_session_gets_its_own_holder_id_and_the_ttl_is_the_deadline_plus_a_margin():
    a, b = PostgresRequestGate(pg_engine_object()), PostgresRequestGate(pg_engine_object(), deadline_s=30.0)
    short = PostgresRequestGate(pg_engine_object(), deadline_s=0.2)
    assert a._holder != b._holder and len(a._holder) == 36
    assert a._ttl == timedelta(seconds=60) and short._ttl == timedelta(seconds=31)


@pytest.mark.parametrize("kwargs", [{"deadline_s": 0}, {"deadline_s": -1}, {"deadline_s": 3601}, {"holder_id": ""},
                                    {"holder_id": "x" * 37}])
def test_bad_constructor_values_are_refused(kwargs):
    with pytest.raises(ValueError):
        PostgresRequestGate(pg_engine_object(), **kwargs)


def test_this_gate_does_not_unlock_real_network_transports():
    gate = PostgresRequestGate(pg_engine_object())
    with pytest.raises(ProviderGateUnavailable):
        make_transport(gate=gate)
    with pytest.raises(ProviderGateUnavailable):
        make_transport(http_transport=httpx.HTTPTransport(), gate=gate)


def test_nothing_in_the_application_uses_the_gate_yet():
    # provider_clearance.py (D-020 S7) reuses the gate's short-transaction helpers and is the ONLY reviewed exception;
    # no transport, worker or probe may use the gate yet.
    allowed = {"provider_gate.py", "provider_clearance.py"}
    users = [p.name for p in (ROOT / "tradeplat").rglob("*.py")
             if p.name not in allowed and "provider_gate" in p.read_text(encoding="utf-8")]
    scripts = [p.name for p in (ROOT / "scripts").rglob("*.py") if "provider_gate" in p.read_text(encoding="utf-8")]
    assert users == [] and scripts == []


def test_the_gate_module_keeps_no_transaction_control_names_of_the_lease():
    text_ = (ROOT / "tradeplat" / "market_data" / "provider_gate.py").read_text(encoding="utf-8")
    assert "_guard(" not in text_ and "_transaction(" not in text_ and "market_data.lease" not in text_


# --- a fake transaction layer: the same code paths, no database ---

class World:
    """One row in memory. A transaction's writes are applied only if it ends without an error, like COMMIT."""

    def __init__(self, state=None):
        self.state = ProviderState() if state is None else state
        self.pending = None
        self.now = T0
        self.txns = 0
        self.read_error = None
        self.commit_error = None
        self.missing = False

    @contextmanager
    def txn(self, engine):
        self.txns += 1
        self.pending = None
        yield object()
        if self.commit_error is not None:
            raise self.commit_error
        if self.pending is not None:
            self.state = self.pending

    def load(self, s, provider):
        if self.read_error is not None:
            raise self.read_error
        return SimpleNamespace(), require_state(provider, None if self.missing else self.state)

    def store(self, row, state, now):
        self.pending = state


@pytest.fixture
def world(monkeypatch):
    w = World()
    monkeypatch.setattr(pg, "_short_txn", w.txn)
    monkeypatch.setattr(pg, "_load", w.load)
    monkeypatch.setattr(pg, "_db_now", lambda s: w.now)
    monkeypatch.setattr(pg, "_store", w.store)
    return w


def new_gate(**kw):
    return PostgresRequestGate(pg_engine_object(), **kw)


def test_check_commits_the_marker_before_it_returns_and_only_then_remembers_the_epoch(world):
    gate = new_gate()
    gate.check("/api/v3/time")
    assert world.state.in_flight_holder == gate._holder and world.state.in_flight_epoch == 1
    assert gate._epoch == 1 and world.txns == 1


def test_every_check_is_its_own_transaction_that_re_proves_ownership(world):
    gate = new_gate()
    for _ in range(3):
        world.now += timedelta(seconds=5)
        gate.check("/api/v3/time")
    assert world.txns == 3 and world.state.in_flight_epoch == 1  # same epoch, extended each time
    assert world.state.in_flight_until == world.now + gate._ttl


def test_a_foreign_marker_refuses_and_changes_nothing(world):
    first, second = new_gate(), new_gate()
    first.check("/p")
    before = world.state
    with pytest.raises(ProviderGateUnavailable) as caught:
        second.check("/p")
    assert caught.value.proven_unsent and world.state == before and second._epoch is None and not second.ended


def test_a_displaced_session_is_ended_for_good(world):
    old = new_gate()
    old.check("/p")
    world.now += old._ttl + timedelta(seconds=1)
    new_gate().check("/p")  # takes over the expired marker
    with pytest.raises(SessionLost):
        old.check("/p")
    assert old.ended
    txns = world.txns
    with pytest.raises(SessionLost):
        old.check("/p")  # refused without touching the database at all
    assert world.txns == txns


def test_an_expired_own_marker_is_not_revived(world):
    gate = new_gate()
    gate.check("/p")
    world.now += gate._ttl + timedelta(seconds=1)
    with pytest.raises(SessionLost):
        gate.check("/p")
    assert gate.ended


def test_a_missing_row_refuses_and_nothing_is_created(world):
    world.missing = True
    gate = new_gate()
    with pytest.raises(ProviderGateUnavailable, match="no provider_state row") as caught:
        gate.check("/p")
    assert caught.value.proven_unsent and world.state == ProviderState() and world.pending is None


def test_a_restriction_in_the_row_refuses_every_check(world):
    for state, error in [(replace(ProviderState(), manual_block=True), GeoRestricted),
                         (replace(ProviderState(), ban_until=T0 + timedelta(hours=1)), ProviderBanned),
                         (replace(ProviderState(), cooldown_until=T0 + timedelta(hours=1)), RateLimited)]:
        world.state = state
        with pytest.raises(error) as caught:
            new_gate().check("/api/v3/time")
        assert caught.value.proven_unsent and caught.value.endpoint == "/api/v3/time"


@pytest.mark.parametrize("error", [OperationalError("SELECT", {}, Exception("lock timeout")), RuntimeError("boom"),
                                   OSError("socket")])
def test_a_database_failure_before_the_commit_refuses_as_unsent_without_ending_the_session(world, error):
    gate = new_gate()
    gate.check("/p")
    world.read_error = error
    with pytest.raises(ProviderGateUnavailable) as caught:
        gate.check("/p")
    assert caught.value.proven_unsent and caught.value.__cause__ is error and not gate.ended
    world.read_error = None
    gate.check("/p")  # the next attempt re-proves ownership from the database


def test_an_unknown_commit_outcome_fails_closed_and_ends_the_session(world):
    gate = new_gate()
    world.commit_error = CommitUnknown("lost")
    with pytest.raises(ProviderGateUnavailable) as caught:
        gate.check("/p")
    assert caught.value.proven_unsent and gate.ended and gate._epoch is None  # never trusted
    world.commit_error = None
    txns = world.txns
    with pytest.raises(SessionLost):
        gate.check("/p")
    assert world.txns == txns


def test_an_unknown_commit_leaves_a_marker_that_blocks_a_new_session_until_it_expires(world):
    dead = new_gate()
    world.commit_error = None
    dead.check("/p")  # the marker WAS saved, but suppose the reply was lost: model it as ended
    dead._ended = True
    successor = new_gate()
    with pytest.raises(ProviderGateUnavailable):
        successor.check("/p")
    world.now += dead._ttl
    successor.check("/p")
    assert world.state.in_flight_epoch == 2


# --- record ---

def test_record_saves_a_restriction_without_owning_the_marker(world):
    world.state = replace(ProviderState(), in_flight_holder="someone-else", in_flight_epoch=4,
                          in_flight_until=T0 + timedelta(seconds=30))
    new_gate().record(RL, 429, valid(90))
    assert world.state.cooldown_until == T0 + timedelta(seconds=90) and world.state.strikes == 1
    assert world.state.in_flight_holder == "someone-else"  # the foreign marker is untouched


def test_record_works_after_the_own_marker_expired(world):
    gate = new_gate()
    gate.check("/p")
    world.now += gate._ttl + timedelta(hours=1)
    gate.record(BAN, 418, ABSENT)
    assert world.state.ban_until == world.now + timedelta(seconds=120)


def test_record_only_extends(world):
    gate = new_gate()
    gate.record(RL, 429, valid(500))
    long_until = world.state.cooldown_until
    world.now += timedelta(seconds=1)
    gate.record(RL, 429, valid(1))
    assert world.state.cooldown_until >= long_until and world.state.strikes == 1


def test_record_keeps_an_over_seven_day_value_as_a_manual_block(world):
    new_gate().record(RL, 429, valid(604_801))
    assert world.state.manual_block and world.state.requested_wait_s == 604_801


@pytest.mark.parametrize("fault", ["read", "commit", "missing", "mismatch"])
def test_a_restriction_that_cannot_be_saved_fails_closed_as_sent_and_ends_the_session(world, fault):
    gate = new_gate()
    status = 429
    if fault == "read":
        world.read_error = OperationalError("SELECT", {}, Exception("down"))
    elif fault == "commit":
        world.commit_error = CommitUnknown("lost")
    elif fault == "missing":
        world.missing = True
    else:
        status = 418  # RATE_LIMIT with 418 is a programming error: refused, not guessed
    with pytest.raises(ProviderGateUnavailable) as caught:
        gate.record(RL, status, ABSENT)
    assert caught.value.request_sent is True and not caught.value.proven_unsent and gate.ended


# --- finish ---

def test_finish_success_clears_only_the_own_live_marker_and_resets_strikes(world):
    world.state = replace(ProviderState(), strikes=3)
    gate = new_gate()
    gate.check("/p")
    gate.finish(GateOutcome.SUCCESS)
    assert world.state.in_flight_holder is None and world.state.strikes == 0 and world.state.in_flight_epoch == 1
    assert gate.ended


def test_finish_success_keeps_strikes_while_a_restriction_is_active(world):
    gate = new_gate()
    gate.check("/p")
    gate.record(RL, 429, ABSENT)
    gate.finish(GateOutcome.SUCCESS)
    assert world.state.in_flight_holder is None and world.state.strikes == 1


def test_finish_failed_clears_the_marker_but_never_resets_strikes(world):
    world.state = replace(ProviderState(), strikes=3)
    gate = new_gate()
    gate.check("/p")
    gate.finish(GateOutcome.FAILED)
    assert world.state.in_flight_holder is None and world.state.strikes == 3


def test_finish_unknown_keeps_the_marker_and_does_not_even_open_a_transaction(world):
    gate = new_gate()
    gate.check("/p")
    marker, txns = world.state.in_flight_holder, world.txns
    gate.finish(GateOutcome.UNKNOWN)
    assert world.state.in_flight_holder == marker and world.txns == txns and gate.ended


def test_a_wrong_owner_never_clears_anothers_marker(world, caplog):
    mine, other = new_gate(), new_gate()
    mine.check("/p")
    world.state = replace(world.state, in_flight_holder=other._holder)  # someone else took over the row
    before = world.state
    with caplog.at_level(logging.WARNING):
        mine.finish(GateOutcome.SUCCESS)
    assert world.state == before and "changed nothing" in caplog.text
    other.finish(GateOutcome.SUCCESS)  # never held it itself: also nothing
    assert world.state == before


def test_finish_after_the_marker_expired_resets_nothing(world):
    world.state = replace(ProviderState(), strikes=2)
    gate = new_gate()
    gate.check("/p")
    world.now += gate._ttl + timedelta(seconds=1)
    gate.finish(GateOutcome.SUCCESS)
    assert world.state.strikes == 2


def test_finish_without_ever_holding_does_nothing(world):
    gate = new_gate()
    gate.finish(GateOutcome.SUCCESS)
    assert world.txns == 0 and gate.ended


@pytest.mark.parametrize("fault", ["read", "commit"])
def test_a_finish_failure_is_logged_not_raised_and_keeps_the_marker(world, caplog, fault):
    gate = new_gate()
    gate.check("/p")
    if fault == "read":
        world.read_error = OperationalError("SELECT", {}, Exception("down"))
    else:
        world.commit_error = CommitUnknown("lost")
    marker = world.state.in_flight_holder
    with caplog.at_level(logging.WARNING):
        gate.finish(GateOutcome.SUCCESS)  # must not raise: it would mask the caller's own error
    assert world.state.in_flight_holder == marker and "stays until it expires" in caplog.text and gate.ended


def test_log_lines_carry_no_values_only_the_error_type(world, caplog):
    gate = new_gate()
    gate.check("/p")
    world.read_error = OperationalError("SELECT secret_value", {"x": "secret_param"}, Exception("secret_detail"))
    with caplog.at_level(logging.WARNING):
        gate.finish(GateOutcome.SUCCESS)
    assert "secret" not in caplog.text and "OperationalError" in caplog.text


# ===================== part 2: real PostgreSQL (skipped locally, required in CI) =====================

@pytest.fixture
def engine(postgres_db):
    e = create_engine(postgres_db)
    yield e
    e.dispose()  # before postgres_db downgrades the schema


def row(engine):
    with engine.connect() as c:
        return c.execute(text(
            "SELECT manual_block, ban_until, cooldown_until, strikes, last_restriction_kind, last_http_status, "
            "requested_wait_s, in_flight_holder, in_flight_epoch, in_flight_until FROM provider_state "
            "WHERE provider = 'binance_spot'")).one()


def sql(engine, statement, **params):
    with engine.begin() as c:
        result = c.execute(text(statement), params)
        return result.all() if result.returns_rows else []  # UPDATE/DELETE without RETURNING has no rows


def test_sql_helper_returns_rows_only_for_row_returning_statements():  # offline (SQLite): guards the CI helper bug
    e = create_engine("sqlite://")
    assert sql(e, "CREATE TABLE t (a INTEGER)") == []
    assert sql(e, "INSERT INTO t VALUES (1)") == []
    assert sql(e, "UPDATE t SET a = 2") == []
    assert sql(e, "SELECT a FROM t")[0][0] == 2
    assert sql(e, "UPDATE t SET a = 3 RETURNING a")[0][0] == 3
    with pytest.raises(OperationalError):
        sql(e, "SELECT * FROM missing")


def test_pg_check_commits_a_marker_with_epoch_one(engine):
    gate = PostgresRequestGate(engine)
    gate.check("/api/v3/time")
    r = row(engine)  # a separate connection: it is committed
    assert r.in_flight_holder == gate._holder and r.in_flight_epoch == 1 and r.in_flight_until is not None


def test_pg_a_second_session_is_refused_while_the_first_holds_and_the_first_may_continue(engine):
    first, second = PostgresRequestGate(engine), PostgresRequestGate(engine)
    first.check("/p")
    with pytest.raises(ProviderGateUnavailable) as caught:
        second.check("/p")
    assert caught.value.proven_unsent
    first.check("/p")
    assert row(engine).in_flight_epoch == 1 and row(engine).in_flight_holder == first._holder


def test_pg_epoch_increases_for_every_new_holder(engine):
    for expected in (1, 2, 3):
        gate = PostgresRequestGate(engine)
        gate.check("/p")
        assert row(engine).in_flight_epoch == expected
        gate.finish(GateOutcome.FAILED)
    assert row(engine).in_flight_holder is None


def test_pg_an_expired_marker_is_overwritten_and_the_old_session_is_ended(engine):
    old = PostgresRequestGate(engine)
    old.check("/p")
    sql(engine, "UPDATE provider_state SET in_flight_until = clock_timestamp() - interval '1 second' "
               "WHERE provider = 'binance_spot'")
    new = PostgresRequestGate(engine)
    new.check("/p")
    assert row(engine).in_flight_holder == new._holder and row(engine).in_flight_epoch == 2
    with pytest.raises(SessionLost):
        old.check("/p")
    assert old.ended


def test_pg_time_is_the_database_clock(engine):
    sql(engine, "UPDATE provider_state SET in_flight_holder = 'other', in_flight_epoch = 7, "
                "in_flight_until = clock_timestamp() + interval '1 hour' WHERE provider = 'binance_spot'")
    with pytest.raises(ProviderGateUnavailable):
        PostgresRequestGate(engine).check("/p")  # live by the database's clock, whatever this machine thinks
    PostgresRequestGate(engine).record(RL, 429, valid(90))
    left = sql(engine, "SELECT extract(epoch FROM cooldown_until - clock_timestamp()) FROM provider_state "
                       "WHERE provider = 'binance_spot'")[0][0]
    assert 80 < float(left) <= 90


def test_pg_restrictions_persist_refuse_checks_and_only_extend(engine):
    PostgresRequestGate(engine).record(RL, 429, valid(500))
    r = row(engine)
    assert r.strikes == 1 and r.last_restriction_kind == "RATE_LIMIT" and r.last_http_status == 429
    with pytest.raises(RateLimited) as caught:
        PostgresRequestGate(engine).check("/p")
    assert caught.value.proven_unsent
    PostgresRequestGate(engine).record(RL, 429, valid(1))
    r2 = row(engine)
    assert r2.cooldown_until >= r.cooldown_until and r2.strikes == 1  # an older, shorter value never shortens


def test_pg_a_ban_and_a_manual_block(engine):
    PostgresRequestGate(engine).record(BAN, 418, ABSENT)
    with pytest.raises(ProviderBanned):
        PostgresRequestGate(engine).check("/p")
    PostgresRequestGate(engine).record(GEO, 451, ABSENT)
    with pytest.raises(GeoRestricted):
        PostgresRequestGate(engine).check("/p")
    assert row(engine).manual_block is True
    PostgresRequestGate(engine).record(RL, 429, valid(604_801))
    assert row(engine).requested_wait_s == 604_801


def test_pg_record_works_without_the_marker_and_after_it_expired(engine):
    gate = PostgresRequestGate(engine)
    gate.check("/p")
    sql(engine, "UPDATE provider_state SET in_flight_until = clock_timestamp() - interval '1 minute' "
               "WHERE provider = 'binance_spot'")
    gate.record(RL, 429, ABSENT)
    assert row(engine).strikes == 1


def test_pg_finish_rules(engine):
    sql(engine, "UPDATE provider_state SET strikes = 3 WHERE provider = 'binance_spot'")
    ok = PostgresRequestGate(engine)
    ok.check("/p")
    ok.finish(GateOutcome.SUCCESS)
    r = row(engine)
    assert r.strikes == 0 and r.in_flight_holder is None and r.in_flight_epoch == 1
    unknown = PostgresRequestGate(engine)
    unknown.check("/p")
    unknown.finish(GateOutcome.UNKNOWN)
    assert row(engine).in_flight_holder == unknown._holder  # kept until it expires
    sql(engine, "UPDATE provider_state SET in_flight_until = clock_timestamp() - interval '1 second', strikes = 2 "
               "WHERE provider = 'binance_spot'")
    late = PostgresRequestGate(engine)
    late.check("/p")
    sql(engine, "UPDATE provider_state SET in_flight_holder = 'someone', strikes = 2 WHERE provider = 'binance_spot'")
    late.finish(GateOutcome.SUCCESS)  # not ours any more
    r = row(engine)
    assert r.in_flight_holder == "someone" and r.strikes == 2


def test_pg_success_while_restricted_keeps_the_strikes(engine):
    gate = PostgresRequestGate(engine)
    gate.check("/p")
    gate.record(RL, 429, ABSENT)
    gate.finish(GateOutcome.SUCCESS)
    assert row(engine).strikes == 1 and row(engine).in_flight_holder is None


def test_pg_a_missing_row_refuses_and_is_not_recreated(engine):
    sql(engine, "DELETE FROM provider_state")
    with pytest.raises(ProviderGateUnavailable, match="no provider_state row") as caught:
        PostgresRequestGate(engine).check("/p")
    assert caught.value.proven_unsent
    with pytest.raises(ProviderGateUnavailable):
        PostgresRequestGate(engine).record(RL, 429, ABSENT)
    assert sql(engine, "SELECT count(*) FROM provider_state")[0][0] == 0


def test_pg_other_provider_names_are_refused_even_if_a_row_exists(engine):
    sql(engine, "INSERT INTO provider_state (provider, updated_at) VALUES ('other', clock_timestamp())")
    with pytest.raises(ProviderGateUnavailable):
        PostgresRequestGate(engine, "other")


def test_pg_a_locked_row_times_out_and_fails_closed(engine, monkeypatch):
    monkeypatch.setattr(pg, "LOCK_TIMEOUT_MS", 300)
    with engine.connect() as blocker:
        blocker.execute(text("SELECT 1 FROM provider_state FOR UPDATE"))
        with pytest.raises(ProviderGateUnavailable) as caught:
            PostgresRequestGate(engine).check("/p")
        assert caught.value.proven_unsent and isinstance(caught.value.__cause__, OperationalError)
        gate = PostgresRequestGate(engine)
        with pytest.raises(ProviderGateUnavailable) as recording:
            gate.record(RL, 429, ABSENT)
        assert recording.value.request_sent is True and gate.ended
        blocker.rollback()
    assert row(engine).strikes == 0  # the failed record saved nothing


def test_pg_no_transaction_is_left_open_after_any_call(engine):
    gate = PostgresRequestGate(engine)
    gate.check("/p")
    gate.record(RL, 429, ABSENT)
    gate.finish(GateOutcome.SUCCESS)
    idle = sql(engine, "SELECT count(*) FROM pg_stat_activity WHERE state = 'idle in transaction' "
                       "AND datname = current_database() AND pid <> pg_backend_pid()")[0][0]
    assert idle == 0


# --- observable finish results and record failures (fake layer; the PostgreSQL ones are above) ---

def test_finish_status_is_released_only_after_a_committed_release(world):
    from tradeplat.market_data.provider_gate import FinishStatus

    gate = new_gate()
    assert gate.finish_status is FinishStatus.NOT_FINISHED
    gate.check("/p")
    gate.finish(GateOutcome.SUCCESS)
    assert gate.finish_status is FinishStatus.RELEASED and gate.finish_error is None


def test_a_failed_cleanup_is_never_reported_as_released(world):
    from tradeplat.market_data.provider_gate import FinishStatus

    for fault in (OperationalError("SELECT", {}, Exception("down")), CommitUnknown("lost")):
        gate = new_gate()
        world.read_error = world.commit_error = None
        world.state = ProviderState()
        gate.check("/p")
        if isinstance(fault, CommitUnknown):
            world.commit_error = fault
        else:
            world.read_error = fault
        gate.finish(GateOutcome.SUCCESS)
        assert gate.finish_status is FinishStatus.FAILED and gate.finish_status is not FinishStatus.RELEASED
        assert gate.finish_error == type(fault).__name__
        assert world.state.in_flight_holder == gate._holder  # the marker was not released


def test_finish_status_for_unknown_unowned_and_never_held(world):
    from tradeplat.market_data.provider_gate import FinishStatus

    unknown, never, lost = new_gate(), new_gate(), new_gate()
    unknown.check("/p")
    unknown.finish(GateOutcome.UNKNOWN)
    never.finish(GateOutcome.SUCCESS)
    world.state = ProviderState()
    lost.check("/p")
    world.state = replace(world.state, in_flight_holder="someone")
    lost.finish(GateOutcome.SUCCESS)
    assert (unknown.finish_status, never.finish_status, lost.finish_status) == (
        FinishStatus.KEPT_UNKNOWN, FinishStatus.NOT_HELD, FinishStatus.NOT_OWNED)


def test_a_finish_failure_does_not_replace_or_hide_the_callers_error(world):
    gate = new_gate()
    gate.check("/p")
    world.read_error = OperationalError("SELECT", {}, Exception("down"))
    with pytest.raises(KeyError):
        try:
            raise KeyError("the original transport error")
        finally:
            gate.finish(GateOutcome.FAILED)  # runs during unwinding: it must not raise or swallow the KeyError


def test_a_failed_restriction_write_leaves_the_marker_so_a_new_session_waits(world):
    first = new_gate()
    first.check("/p")
    world.commit_error = CommitUnknown("lost")
    with pytest.raises(ProviderGateUnavailable) as caught:
        first.record(RL, 429, ABSENT)
    assert caught.value.request_sent is True and first.ended
    world.commit_error = None
    assert world.state.in_flight_holder == first._holder and world.state.cooldown_until is None  # nothing was saved
    with pytest.raises(ProviderGateUnavailable):
        new_gate().check("/p")  # the live marker blocks a successor for one marker lifetime...
    world.now += first._ttl
    new_gate().check("/p")  # ...after which the lost restriction is simply unknown: a documented crash window


def test_pg_binance_scoped_updates_leave_the_other_provider_rows_clear(engine):
    sql(engine, "UPDATE provider_state SET strikes = 3, in_flight_holder = 'h', "
                "in_flight_until = clock_timestamp() WHERE provider = 'binance_spot'")
    assert sql(engine, "SELECT strikes FROM provider_state WHERE provider = 'binance_spot'")[0][0] == 3
    assert sql(engine, "SELECT count(*) FROM provider_state WHERE provider <> 'binance_spot' AND (strikes <> 0 "
                       "OR manual_block OR in_flight_holder IS NOT NULL OR in_flight_until IS NOT NULL)")[0][0] == 0
