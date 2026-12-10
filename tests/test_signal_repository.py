# ruff: noqa: S608  (test SQL is built only from constants in this file)
"""M4.9d: the transactional signal repository.

Offline: the transaction logic runs on disposable SQLite files through the `_SUPPORTED` seam (PostgreSQL-only
statements, i.e. timeouts and READ ONLY, are skipped there). The `TestPostgres` class needs the CI PostgreSQL
service and is SKIPPED locally: nothing about real PostgreSQL behaviour (row locks, trigger functions, timeouts)
is claimed by the offline tests.
"""
import shutil
import threading
from types import SimpleNamespace

import pytest
from alembic import command
from sqlalchemy import create_engine, event, text
from sqlalchemy.exc import OperationalError

from tests.test_analytics_mtf import H1
from tests.test_strategies_momentum import decide
from tradeplat.db import alembic_config
from tradeplat.signals import repository as repo
from tradeplat.signals.repository import (
    CommitOutcomeUnknown,
    CorruptHistory,
    Found,
    LockTimeout,
    OperationConflict,
    PolicyMissing,
    SignalBackendError,
    StreamMissing,
)
from tradeplat.strategies.contract import Signal
from tradeplat.strategies.errors import LifecycleError, PayloadError
from tradeplat.strategies.lifecycle import EventKind as K
from tradeplat.strategies.lifecycle import LifecyclePolicy

BASE = decide()
assert isinstance(BASE, Signal)
T0, EXP, HOUR = BASE.decision_time_ms, BASE.expires_at_ms, H1.duration_ms
GROUP = (BASE.strategy_id, BASE.exchange, BASE.symbol, BASE.timeframe)
P1, P2 = LifecyclePolicy(), LifecyclePolicy(max_active=2, version=2)
TABLES = ("signals", "signal_revisions", "signal_lifecycle_events", "signal_policy_changes")


def later(n: int, **changes) -> Signal:
    """A different logical signal (new decision candle) n hours after BASE, in the same group."""
    return BASE.revised(decision_candle_open_ms=BASE.decision_candle_open_ms + n * HOUR,
                        decision_time_ms=T0 + n * HOUR, expires_at_ms=EXP + n * HOUR, **changes)


REVISED = BASE.revised(confidence_score=0.5)  # same signal_id, new content


# ---------- fixtures and helpers ----------

@pytest.fixture(scope="module")
def template(tmp_path_factory):
    path = tmp_path_factory.mktemp("repo") / "template.db"
    command.upgrade(alembic_config(f"sqlite:///{path}"), "head")
    return path


def provision(engine, *, group=GROUP, stream_id=1, policies=(P1, P2), current=1):
    with engine.begin() as c:
        for i, p in enumerate(policies, start=1):
            c.execute(text("INSERT INTO lifecycle_policies (policy_id, version, cooldown_bars, max_active, "
                           "canonical_text, policy_hash) VALUES (:i, :v, :c, :m, :t, :h)"),
                      {"i": i, "v": p.version, "c": p.cooldown_bars, "m": p.max_active, "t": p.canonical_text,
                       "h": p.policy_hash})
        c.execute(text("INSERT INTO signal_streams (stream_id, strategy_id, exchange, symbol, timeframe, policy_id) "
                       "VALUES (:s, :a, :b, :c, :d, :p)"),
                  {"s": stream_id, "a": group[0], "b": group[1], "c": group[2], "d": group[3].value, "p": current})


@pytest.fixture
def engine(template, tmp_path, monkeypatch):
    monkeypatch.setattr(repo, "_SUPPORTED", ("postgresql", "sqlite"))
    path = tmp_path / "r.sqlite"
    shutil.copy(template, path)
    e = create_engine(f"sqlite:///{path}")

    @event.listens_for(e, "connect")
    def pragma(dbapi_connection, _record):
        dbapi_connection.execute("PRAGMA foreign_keys=ON")

    provision(e)
    yield e
    e.dispose()


def count(engine, table):
    with engine.connect() as c:
        return c.execute(text(f"SELECT COUNT(*) FROM {table}")).scalar_one()


def counts(engine):
    return {t: count(engine, t) for t in TABLES}


def next_sequence(engine):
    with engine.connect() as c:
        return c.execute(text("SELECT next_sequence FROM signal_streams")).scalar_one()


def tamper(engine, *statements):
    """Damage the stored rows the way only a privileged user could: drop the append-only triggers first."""
    with engine.begin() as c:
        for (name,) in c.execute(text("SELECT name FROM sqlite_master WHERE type = 'trigger'")).all():
            c.execute(text(f"DROP TRIGGER {name}"))
        for statement in statements:
            c.execute(text(statement))


# ---------- boundaries ----------

def test_sqlite_and_other_backends_are_refused(template, tmp_path):
    path = tmp_path / "x.sqlite"
    shutil.copy(template, path)
    e = create_engine(f"sqlite:///{path}")
    provision(e)
    calls = (lambda: repo.submit_signal(e, BASE, T0),
             lambda: repo.invalidate_signal(e, GROUP, BASE.signal_id, T0, T0, "why"),
             lambda: repo.expire_due_signals(e, GROUP, T0),
             lambda: repo.change_policy(e, GROUP, P2.policy_hash, change_id="c", actor="a", reason="r"),
             lambda: repo.read_log(e, GROUP), lambda: repo.reconcile(e, ["0" * 64]))
    for call in calls:
        with pytest.raises(SignalBackendError, match="needs PostgreSQL"):
            call()
    assert counts(e) == dict.fromkeys(TABLES, 0)
    e.dispose()
    assert repo._SUPPORTED == ("postgresql",)


def test_the_repository_has_no_execution_or_provider_authority():
    src = open(repo.__file__, encoding="utf-8").read()
    for word in ("place_order", "submit_order", "PortfolioSnapshot", "RiskDecision", "httpx", "socket",
                 "tradeplat.market_data", "tradeplat.trading", "tradeplat.api", "requests"):
        assert word not in src, word
    assert (repo.LOCK_TIMEOUT_MS, repo.STATEMENT_TIMEOUT_MS, repo.IDLE_IN_TRANSACTION_TIMEOUT_MS) == (
        5_000, 10_000, 15_000)


def test_the_strategies_package_still_does_not_import_the_repository():
    from pathlib import Path
    root = Path(repo.__file__).resolve().parent.parent / "strategies"
    assert all("tradeplat.signals" not in f.read_text(encoding="utf-8") for f in root.rglob("*.py"))


def test_missing_stream_and_policy_create_nothing(engine):
    other = (BASE.strategy_id, BASE.exchange, "ETHUSDT", BASE.timeframe)
    with pytest.raises(StreamMissing):
        repo.expire_due_signals(engine, other, T0)
    with pytest.raises(StreamMissing):
        repo.read_log(engine, other)
    with pytest.raises(PolicyMissing):
        repo.change_policy(engine, GROUP, "f" * 64, change_id="c", actor="a", reason="r")
    assert counts(engine) == dict.fromkeys(TABLES, 0)
    with engine.connect() as c:
        assert c.execute(text("SELECT COUNT(*) FROM signal_streams")).scalar_one() == 1
        assert c.execute(text("SELECT COUNT(*) FROM lifecycle_policies")).scalar_one() == 2


def test_requests_are_validated_before_the_database_is_used(engine):
    with pytest.raises(TypeError):
        repo.submit_signal(engine, "not a signal", T0)
    for bad in (-1, True, 2**63, 1.5):
        with pytest.raises(PayloadError):
            repo.submit_signal(engine, BASE, bad)
    with pytest.raises(PayloadError):
        repo.submit_signal(engine, BASE, T0, operation_id="x" * 129)
    for reason in ("", "  ", "x" * 501):
        with pytest.raises(ValueError):
            repo.invalidate_signal(engine, GROUP, BASE.signal_id, T0, T0, reason)
    for kw in ({"change_id": ""}, {"change_id": "x" * 65}, {"actor": " "}, {"reason": ""}):
        args = {"change_id": "c", "actor": "a", "reason": "r"} | kw
        with pytest.raises(ValueError):
            repo.change_policy(engine, GROUP, P2.policy_hash, **args)
    with pytest.raises(ValueError):
        repo.reconcile(engine, [])
    assert counts(engine) == dict.fromkeys(TABLES, 0)


# ---------- accept, revise, replay ----------

def test_accept_stores_signal_revision_event_and_advances_the_counter(engine):
    result = repo.submit_signal(engine, BASE, T0)
    (event_,) = result.events
    assert not result.replayed and event_.kind is K.ACCEPTED and event_.sequence == 0 and event_.signal == BASE
    assert counts(engine) == {"signals": 1, "signal_revisions": 1, "signal_lifecycle_events": 1,
                              "signal_policy_changes": 0}
    assert next_sequence(engine) == 1
    with engine.connect() as c:
        row = c.execute(text("SELECT accepted_sequence, accepted_at_ms, original_expires_at_ms, policy_id, direction, "
                             "created_at IS NOT NULL FROM signals")).one()
        assert row == (0, T0, EXP, 1, "LONG", 1)
        ev = c.execute(text("SELECT policy_id, known_signal_id, revision_no, terminal, recorded_at IS NOT NULL "
                            "FROM signal_lifecycle_events")).one()
        assert ev == (1, BASE.signal_id, 0, None, 1)
    assert repo.read_log(engine, GROUP) == (event_,)


def test_the_same_operation_is_replayed_not_repeated(engine):
    first = repo.submit_signal(engine, BASE, T0, operation_id="op1")
    again = repo.submit_signal(engine, BASE, T0, operation_id="op1")
    assert again.replayed and again.events == first.events
    assert counts(engine)["signal_lifecycle_events"] == 1 and next_sequence(engine) == 1
    # a deliberately different operation at the same time is a new (duplicate-suppression) event
    other = repo.submit_signal(engine, BASE, T0, operation_id="op2")
    assert not other.replayed and other.events[0].kind is K.SUPPRESSED_DUPLICATE
    # and the original keys are found whichever outcome was recorded
    assert repo.reconcile(engine, repo.submit_keys(BASE, T0, "op1")).status is Found.FOUND


def test_a_revision_keeps_the_original_expiry_and_all_history(engine):
    repo.submit_signal(engine, BASE, T0)
    rev = repo.submit_signal(engine, REVISED, T0 + 1).events[0]
    assert rev.kind is K.REVISED and rev.expires_at_ms == EXP and rev.signal == REVISED
    with engine.connect() as c:
        rows = c.execute(text("SELECT revision_no, content_fingerprint FROM signal_revisions "
                              "ORDER BY revision_no")).all()
        assert rows == [(0, BASE.content_fingerprint), (1, REVISED.content_fingerprint)]
        numbers = c.execute(text("SELECT revision_no FROM signal_lifecycle_events ORDER BY sequence")).all()
        assert numbers == [(0,), (1,)]
        assert c.execute(text("SELECT original_expires_at_ms FROM signals")).scalar_one() == EXP
    assert [e.sequence for e in repo.read_log(engine, GROUP)] == [0, 1]


def test_suppressions_are_audit_only(engine):
    repo.submit_signal(engine, BASE, T0)
    before = counts(engine)
    dup = repo.submit_signal(engine, BASE, T0 + 5, operation_id="again").events[0]
    cool = repo.submit_signal(engine, later(1), T0 + HOUR).events[0]  # a new id while one is active (max_active 1)
    assert (dup.kind, cool.kind) == (K.SUPPRESSED_DUPLICATE, K.SUPPRESSED_COOLDOWN)
    after = counts(engine)
    assert after["signals"] == before["signals"] and after["signal_revisions"] == before["signal_revisions"]
    assert after["signal_lifecycle_events"] == 3 and next_sequence(engine) == 3
    with engine.connect() as c:
        rows = c.execute(text("SELECT kind, known_signal_id, policy_id, revision_no, terminal FROM "
                              "signal_lifecycle_events WHERE sequence > 0 ORDER BY sequence")).all()
    assert rows == [("suppressed_duplicate", BASE.signal_id, None, None, None),
                    ("suppressed_cooldown", None, 1, None, None)]
    assert repo.read_log(engine, GROUP)[2].signal_id == later(1).signal_id  # the suppressed id is on record


def test_cross_signal_cooldown_and_the_policy_in_force(engine):
    repo.submit_signal(engine, BASE, T0)
    assert repo.submit_signal(engine, later(1), T0 + HOUR).events[0].kind is K.SUPPRESSED_COOLDOWN
    repo.change_policy(engine, GROUP, P2.policy_hash, change_id="c1", actor="op", reason="allow two")
    accepted = repo.submit_signal(engine, later(1), T0 + HOUR, operation_id="after").events[0]
    assert accepted.kind is K.ACCEPTED  # max_active 2 now
    with engine.connect() as c:
        assert c.execute(text("SELECT policy_id FROM signals ORDER BY accepted_sequence")).all() == [(1,), (2,)]
    assert [e.kind for e in repo.read_log(engine, GROUP)] == [K.ACCEPTED, K.SUPPRESSED_COOLDOWN, K.ACCEPTED]


def test_streams_and_groups_are_independent(engine):
    eth = (BASE.strategy_id, BASE.exchange, "ETHUSDT", BASE.timeframe)
    with engine.begin() as c:
        c.execute(text("INSERT INTO signal_streams (stream_id, strategy_id, exchange, symbol, timeframe, policy_id) "
                       "VALUES (2, :a, :b, 'ETHUSDT', :d, 1)"), {"a": GROUP[0], "b": GROUP[1], "d": GROUP[3].value})
    repo.submit_signal(engine, BASE, T0)
    sibling = BASE.revised(symbol="ETHUSDT")
    assert repo.submit_signal(engine, sibling, T0).events[0].sequence == 0  # its own counter
    assert len(repo.read_log(engine, GROUP)) == 1 and len(repo.read_log(engine, eth)) == 1


# ---------- expiry and invalidation ----------

def test_expiry_appends_a_terminal_event_once(engine):
    repo.submit_signal(engine, BASE, T0)
    assert repo.expire_due_signals(engine, GROUP, EXP - 1).events == ()  # not yet due
    (expired,) = repo.expire_due_signals(engine, GROUP, EXP).events
    assert expired.kind is K.EXPIRED and expired.expires_at_ms == EXP
    assert repo.expire_due_signals(engine, GROUP, EXP + 1).events == ()  # nothing left: idempotent
    with engine.connect() as c:
        assert c.execute(text("SELECT terminal FROM signal_lifecycle_events WHERE kind = 'expired'")).scalar_one() == 1
    late = repo.submit_signal(engine, BASE, EXP + 2).events[0]  # a terminal id is never reopened
    assert late.kind is K.SUPPRESSED_DUPLICATE and "terminal" in late.detail
    assert repo.reconcile(engine, repo.expire_keys(GROUP, BASE.signal_id, BASE.content_fingerprint, EXP)).status \
        is Found.FOUND


def test_invalidation_is_terminal_and_idempotent(engine):
    repo.submit_signal(engine, BASE, T0)
    first = repo.invalidate_signal(engine, GROUP, BASE.signal_id, T0 + 10, T0 + 5, "level lost", operation_id="i1")
    again = repo.invalidate_signal(engine, GROUP, BASE.signal_id, T0 + 10, T0 + 5, "level lost", operation_id="i1")
    assert first.events[0].kind is K.INVALIDATED and again.replayed and again.events == first.events
    assert counts(engine)["signal_lifecycle_events"] == 2
    before = counts(engine)
    with pytest.raises(LifecycleError):  # a different attempt on a terminal signal
        repo.invalidate_signal(engine, GROUP, BASE.signal_id, T0 + 11, T0 + 5, "again", operation_id="i2")
    with pytest.raises(LifecycleError):  # evidence not yet available
        repo.invalidate_signal(engine, GROUP, BASE.signal_id, T0 + 12, T0 + 13, "future", operation_id="i3")
    assert counts(engine) == before and next_sequence(engine) == 2
    with pytest.raises(LifecycleError):  # unknown signal
        repo.invalidate_signal(engine, GROUP, "e" * 64, T0 + 20, T0 + 5, "x")


def test_an_expired_signal_cannot_be_invalidated(engine):
    repo.submit_signal(engine, BASE, T0)
    with pytest.raises(LifecycleError):
        repo.invalidate_signal(engine, GROUP, BASE.signal_id, EXP, T0 + 5, "too late")
    assert next_sequence(engine) == 1


# ---------- policy changes ----------

def test_policy_change_is_audited_atomically_and_idempotent(engine):
    result = repo.change_policy(engine, GROUP, P2.policy_hash, change_id="chg-1", actor="operator", reason="widen")
    assert (result.change_no, result.previous_policy_id, result.new_policy_id, result.replayed) == (1, 1, 2, False)
    with engine.connect() as c:
        assert c.execute(text("SELECT policy_id, policy_change_count FROM signal_streams")).one() == (2, 1)
        audit = c.execute(text("SELECT change_id, change_no, previous_policy_id, new_policy_id, actor, reason, "
                               "changed_at IS NOT NULL FROM signal_policy_changes")).one()
        assert audit == ("chg-1", 1, 1, 2, "operator", "widen", 1)
    again = repo.change_policy(engine, GROUP, P2.policy_hash, change_id="chg-1", actor="operator", reason="widen")
    assert again.replayed and again.change_no == 1 and count(engine, "signal_policy_changes") == 1
    with pytest.raises(OperationConflict):
        repo.change_policy(engine, GROUP, P2.policy_hash, change_id="chg-1", actor="someone else", reason="widen")
    with pytest.raises(ValueError, match="already uses"):
        repo.change_policy(engine, GROUP, P2.policy_hash, change_id="chg-2", actor="op", reason="again")
    back = repo.change_policy(engine, GROUP, P1.policy_hash, change_id="chg-3", actor="op", reason="revert")
    assert back.change_no == 2 and (back.previous_policy_id, back.new_policy_id) == (2, 1)


def test_a_failed_policy_change_leaves_no_trace(engine, monkeypatch):
    tamper(engine, "UPDATE lifecycle_policies SET max_active = 7 WHERE policy_id = 2")  # the target policy is corrupt
    with pytest.raises(CorruptHistory, match="disagree"):
        repo.change_policy(engine, GROUP, P2.policy_hash, change_id="c", actor="a", reason="r")
    assert count(engine, "signal_policy_changes") == 0
    with engine.connect() as c:
        assert c.execute(text("SELECT policy_id, policy_change_count FROM signal_streams")).one() == (1, 0)


# ---------- fail closed on damaged history ----------

DAMAGE = {
    "payload text changed": "UPDATE signal_revisions SET payload_text = payload_text || ' '",
    "payload hash changed": "UPDATE signal_revisions SET payload_sha256 = '" + "9" * 64 + "'",
    "unknown payload schema": "UPDATE signal_revisions SET payload_schema = 'signal-payload-v1'",  # control: valid
    "counter ahead": "UPDATE signal_streams SET next_sequence = 5",
    "counter behind": "UPDATE signal_streams SET next_sequence = 0",
    "event removed": "DELETE FROM signal_lifecycle_events",
    "revision removed": "UPDATE signal_lifecycle_events SET revision_no = NULL, kind = 'suppressed_duplicate', "
                        "policy_id = NULL, terminal = NULL; DELETE FROM signal_revisions",
    "event fingerprint changed": "UPDATE signal_lifecycle_events SET content_fingerprint = '" + "8" * 64 + "'",
    "event time moved before decision": "UPDATE signal_lifecycle_events SET event_time_ms = 1",
    "signal row disagrees": "UPDATE signals SET accepted_at_ms = accepted_at_ms + 1",
}


@pytest.mark.parametrize("name", [n for n in DAMAGE if n != "unknown payload schema"])
def test_damaged_history_is_refused_and_nothing_is_repaired(engine, name):
    repo.submit_signal(engine, BASE, T0)
    tamper(engine, *DAMAGE[name].split("; "))
    with engine.connect() as c:
        snapshot = [tuple(r) for t in ("signals", "signal_revisions", "signal_lifecycle_events", "signal_streams",
                                       "lifecycle_policies") for r in c.execute(text(f"SELECT * FROM {t}"))]
    for call in (lambda: repo.submit_signal(engine, later(1), T0 + HOUR),
                 lambda: repo.read_log(engine, GROUP),
                 lambda: repo.expire_due_signals(engine, GROUP, EXP),
                 lambda: repo.invalidate_signal(engine, GROUP, BASE.signal_id, T0 + 5, T0 + 4, "x"),
                 lambda: repo.submit_signal(engine, BASE, T0)):  # even a replay does not trust a damaged log
        with pytest.raises(CorruptHistory):
            call()
    with engine.connect() as c:
        again = [tuple(r) for t in ("signals", "signal_revisions", "signal_lifecycle_events", "signal_streams",
                                    "lifecycle_policies") for r in c.execute(text(f"SELECT * FROM {t}"))]
    assert again == snapshot


@pytest.mark.parametrize("sql", [
    "UPDATE lifecycle_policies SET canonical_text = canonical_text || ' ' WHERE policy_id = 1",
    "UPDATE lifecycle_policies SET cooldown_bars = 9 WHERE policy_id = 1",
    "UPDATE lifecycle_policies SET policy_hash = '" + "c" * 64 + "' WHERE policy_id = 1"])
def test_a_damaged_policy_stops_decisions_without_writing(engine, sql):
    repo.submit_signal(engine, BASE, T0)
    tamper(engine, sql)
    before = counts(engine)
    with pytest.raises(CorruptHistory, match="policy"):
        repo.submit_signal(engine, later(1), T0 + HOUR)
    assert counts(engine) == before and next_sequence(engine) == 1


def test_a_signal_may_return_to_earlier_content(engine):
    from tradeplat.strategies.lifecycle import reduce_lifecycle
    repo.submit_signal(engine, BASE, T0)  # A, revision 0
    repo.submit_signal(engine, REVISED, T0 + 1)  # B, revision 1
    third = repo.submit_signal(engine, BASE, T0 + 2).events[0]  # A again, revision 2: a genuine later revision
    assert third.kind is K.REVISED and third.expires_at_ms == EXP and third.signal == BASE
    with engine.connect() as c:
        rows = c.execute(text("SELECT revision_no, content_fingerprint FROM signal_revisions "
                              "ORDER BY revision_no")).all()
        assert rows == [(0, BASE.content_fingerprint), (1, REVISED.content_fingerprint), (2, BASE.content_fingerprint)]
        assert len({r[0] for r in c.execute(text("SELECT operation_key FROM signal_lifecycle_events"))}) == 3
    log = repo.read_log(engine, GROUP)  # full verification passes with a repeated fingerprint
    shown = [reduce_lifecycle(log, t)[0].signal for t in (T0, T0 + 1, T0 + 2)]  # historical replay, chronologically
    assert shown == [BASE, REVISED, BASE]
    same_as_current = repo.submit_signal(engine, BASE, T0 + 3, operation_id="x").events[0]
    assert same_as_current.kind is K.SUPPRESSED_DUPLICATE
    b_again = repo.submit_signal(engine, REVISED, T0 + 3, operation_id="y").events[0]
    assert b_again.kind is K.REVISED  # content seen before, but not the current one: a genuine revision


def test_a_repeat_of_the_same_operation_is_not_a_new_revision(engine):
    repo.submit_signal(engine, BASE, T0)
    repo.submit_signal(engine, REVISED, T0 + 1)
    again = repo.submit_signal(engine, BASE, T0 + 2, operation_id="back")
    replay = repo.submit_signal(engine, BASE, T0 + 2, operation_id="back")
    assert replay.replayed and replay.events == again.events and next_sequence(engine) == 3
    # the first A has the same content but another time: its operation is a different one (distinct keys)
    assert repo.submit_keys(BASE, T0)[0] != repo.submit_keys(BASE, T0 + 2, "back")[1]


def test_stale_and_invalid_revisions_are_refused(engine):
    repo.submit_signal(engine, BASE, T0)
    newer = BASE.revised(decision_time_ms=T0 + HOUR // 2, confidence_score=0.4)
    repo.submit_signal(engine, newer, T0 + HOUR // 2)
    before = counts(engine)
    with pytest.raises(LifecycleError, match="older"):  # content A has an older decision time than the current one
        repo.submit_signal(engine, BASE, T0 + HOUR, operation_id="stale")
    future = newer.revised(decision_time_ms=T0 + HOUR, confidence_score=0.3)
    with pytest.raises(LifecycleError, match="before its decision time"):
        repo.submit_signal(engine, future, T0 + HOUR // 2 + 1, operation_id="early")
    assert counts(engine) == before and next_sequence(engine) == 2


def test_a_stream_pointing_at_a_missing_policy_is_refused(engine):
    tamper(engine, "PRAGMA foreign_keys = OFF", "UPDATE signal_streams SET policy_id = 99")
    with pytest.raises((PolicyMissing, OperationalError)):
        repo.submit_signal(engine, BASE, T0)
    assert counts(engine) == dict.fromkeys(TABLES, 0)


# ---------- the replay checks, exercised directly ----------

def fake_log(events=("event",)):
    return SimpleNamespace(stream=SimpleNamespace(stream_id=1), events=tuple(events),
                           revisions={("s", 0): SimpleNamespace(payload_sha256="aa")})


def test_a_key_used_by_a_different_event_is_a_conflict():
    row = SimpleNamespace(stream_id=1, signal_id="s", event_time_ms=5, content_fingerprint="f", revision_no=0,
                          sequence=0)
    ok = repo._replay(fake_log(), row, signal_id="s", at_ms=5, fingerprint="f", payload_hash="aa")
    assert ok.replayed and ok.events == ("event",)
    for kw in ({"signal_id": "t"}, {"at_ms": 6}, {"fingerprint": "g"}):
        args = {"signal_id": "s", "at_ms": 5, "fingerprint": "f", "payload_hash": "aa"} | kw
        with pytest.raises(OperationConflict, match="different event"):
            repo._replay(fake_log(), row, **args)
    with pytest.raises(OperationConflict, match="different payload"):
        repo._replay(fake_log(), row, signal_id="s", at_ms=5, fingerprint="f", payload_hash="bb")
    other_stream = SimpleNamespace(**(vars(row) | {"stream_id": 2}))
    with pytest.raises(OperationConflict):
        repo._replay(fake_log(), other_stream, signal_id="s", at_ms=5, fingerprint="f")


# ---------- rollback, unknown commit, reconciliation ----------

def test_a_failure_in_the_middle_of_an_append_rolls_everything_back(engine):
    @event.listens_for(engine, "before_cursor_execute")
    def fail(conn, cursor, statement, parameters, context, executemany):
        if statement.startswith("INSERT INTO signal_lifecycle_events"):
            raise RuntimeError("boom after the signal and revision were written")

    with pytest.raises(Exception, match="boom"):
        repo.submit_signal(engine, BASE, T0)
    event.remove(engine, "before_cursor_execute", fail)
    assert counts(engine) == dict.fromkeys(TABLES, 0) and next_sequence(engine) == 0
    assert repo.submit_signal(engine, BASE, T0).events[0].sequence == 0  # and a clean retry works


def lose_connection_at_commit(engine, *, really_commit):
    def boom(conn):
        if really_commit:
            conn.connection.dbapi_connection.commit()  # the change IS stored, then the answer is lost
        raise OperationalError("COMMIT", {}, Exception("connection lost"))

    event.listen(engine, "commit", boom)
    return boom


def test_unknown_commit_outcome_is_reported_and_never_retried(engine):
    boom = lose_connection_at_commit(engine, really_commit=False)
    statements = []

    @event.listens_for(engine, "before_cursor_execute")
    def spy(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    with pytest.raises(CommitOutcomeUnknown):
        repo.submit_signal(engine, BASE, T0)
    event.remove(engine, "commit", boom)
    assert sum(s.startswith("INSERT INTO signal_lifecycle_events") for s in statements) == 1  # not retried
    assert repo.reconcile(engine, repo.submit_keys(BASE, T0)).status is Found.NOT_FOUND  # it did not land


def test_unknown_outcome_that_did_land_is_found_and_a_deliberate_repeat_is_a_replay(engine):
    boom = lose_connection_at_commit(engine, really_commit=True)
    with pytest.raises(CommitOutcomeUnknown):
        repo.submit_signal(engine, BASE, T0, operation_id="o")
    event.remove(engine, "commit", boom)
    found = repo.reconcile(engine, repo.submit_keys(BASE, T0, "o"))
    assert found.status is Found.FOUND and found.kind == "accepted" and found.sequence == 0
    again = repo.submit_signal(engine, BASE, T0, operation_id="o")  # the caller decided to repeat: no second event
    assert again.replayed and count(engine, "signal_lifecycle_events") == 1


def test_reconcile_is_read_only_and_distinguishes_the_three_answers(engine):
    repo.submit_signal(engine, BASE, T0, operation_id="o")
    keys = repo.submit_keys(BASE, T0, "o")
    statements = []

    @event.listens_for(engine, "before_cursor_execute")
    def spy(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement.split()[0].upper())

    before = counts(engine), next_sequence(engine)
    assert repo.reconcile(engine, keys).status is Found.FOUND
    assert repo.reconcile(engine, repo.submit_keys(BASE, T0 + 1, "o")).status is Found.NOT_FOUND
    assert set(statements) == {"SELECT"} and (counts(engine), next_sequence(engine)) == before
    tamper(engine, "UPDATE signal_streams SET next_sequence = 9")
    broken = repo.reconcile(engine, keys)
    assert broken.status is Found.INDETERMINATE and "next_sequence" in broken.detail

    @event.listens_for(engine, "before_cursor_execute")
    def unreadable(conn, cursor, statement, parameters, context, executemany):
        raise OperationalError(statement, {}, Exception("database unavailable"))

    result = repo.reconcile(engine, keys)
    assert result.status is Found.INDETERMINATE and "could not read" in result.detail


def test_events_are_appended_in_one_contiguous_order(engine):
    repo.submit_signal(engine, BASE, T0)
    repo.submit_signal(engine, REVISED, T0 + 1)
    repo.submit_signal(engine, REVISED, T0 + 2, operation_id="d")
    repo.invalidate_signal(engine, GROUP, BASE.signal_id, T0 + 3, T0 + 2, "gone")
    log = repo.read_log(engine, GROUP)
    assert [e.sequence for e in log] == [0, 1, 2, 3] and next_sequence(engine) == 4
    assert [e.kind for e in log] == [K.ACCEPTED, K.REVISED, K.SUPPRESSED_DUPLICATE, K.INVALIDATED]


# ---------- PostgreSQL (CI only) ----------

class TestPostgres:
    """Runs against the PostgreSQL 16 service in CI; SKIPPED locally without TEST_POSTGRES_URL. Written without being
    executed on a developer machine: its first real run is the CI run."""

    @pytest.fixture
    def pg(self, postgres_db):
        e = create_engine(postgres_db)
        provision(e)
        yield e
        e.dispose()

    @staticmethod
    def race(*calls):
        barrier, out = threading.Barrier(len(calls)), [None] * len(calls)

        def run(i, call):
            barrier.wait()
            try:
                out[i] = call()
            except Exception as exc:  # noqa: BLE001 - the outcome of each racer is what the test inspects
                out[i] = exc

        threads = [threading.Thread(target=run, args=(i, c)) for i, c in enumerate(calls)]
        [t.start() for t in threads]
        [t.join(30) for t in threads]
        return out

    def test_concurrent_acceptance_allows_exactly_one(self, pg):
        # four DIFFERENT new signals at the same trusted time: the stream lock serialises them (max_active is 1)
        signals = [BASE.revised(decision_candle_open_ms=BASE.decision_candle_open_ms + n * HOUR,
                                decision_time_ms=T0 + n * HOUR, expires_at_ms=T0 + 20 * HOUR) for n in (1, 2, 3, 4)]
        results = self.race(*[lambda s=s: repo.submit_signal(pg, s, T0 + 4 * HOUR) for s in signals])
        assert [r for r in results if isinstance(r, Exception)] == []
        kinds = sorted(r.events[0].kind.value for r in results)
        assert kinds == ["accepted", "suppressed_cooldown", "suppressed_cooldown", "suppressed_cooldown"]
        log = repo.read_log(pg, GROUP)  # also verifies the whole history
        assert [e.sequence for e in log] == [0, 1, 2, 3] and next_sequence(pg) == 4

    def test_concurrent_revisions_of_one_signal_are_serialised(self, pg):
        repo.submit_signal(pg, BASE, T0)
        variants = [BASE.revised(confidence_score=c) for c in (0.2, 0.3, 0.4)]
        results = self.race(*[lambda v=v: repo.submit_signal(pg, v, T0 + 1) for v in variants])
        assert [r for r in results if isinstance(r, Exception)] == []
        with pg.connect() as c:
            numbers = [r[0] for r in c.execute(text("SELECT revision_no FROM signal_revisions ORDER BY revision_no"))]
        assert numbers == [0, 1, 2, 3] and next_sequence(pg) == 4
        assert len(repo.read_log(pg, GROUP)) == 4

    def test_identical_concurrent_operations_store_one_event(self, pg):
        results = self.race(*[lambda: repo.submit_signal(pg, BASE, T0, operation_id="same") for _ in range(4)])
        assert [r for r in results if isinstance(r, Exception)] == []
        assert sorted(r.replayed for r in results) == [False, True, True, True]
        assert count(pg, "signal_lifecycle_events") == 1 and next_sequence(pg) == 1

    def test_a_b_a_revisions(self, pg):
        repo.submit_signal(pg, BASE, T0)
        repo.submit_signal(pg, REVISED, T0 + 1)
        assert repo.submit_signal(pg, BASE, T0 + 2).events[0].kind is K.REVISED
        with pg.connect() as c:
            rows = c.execute(text("SELECT revision_no, content_fingerprint FROM signal_revisions "
                                  "ORDER BY revision_no")).all()
        assert [r[1] for r in rows] == [BASE.content_fingerprint, REVISED.content_fingerprint,
                                        BASE.content_fingerprint]
        assert [e.sequence for e in repo.read_log(pg, GROUP)] == [0, 1, 2]

    def test_expiry_and_invalidation_race_yields_one_terminal_event(self, pg):
        repo.submit_signal(pg, BASE, T0)
        results = self.race(lambda: repo.expire_due_signals(pg, GROUP, EXP),
                            lambda: repo.invalidate_signal(pg, GROUP, BASE.signal_id, EXP - 1, T0 + 1, "race"))
        with pg.connect() as c:
            assert c.execute(text("SELECT COUNT(*) FROM signal_lifecycle_events WHERE terminal = 1")).scalar_one() == 1
        for r in results:  # the loser is either refused by the lifecycle or has nothing left to expire
            assert not isinstance(r, Exception) or isinstance(r, LifecycleError), r
        assert len(repo.read_log(pg, GROUP)) == 2

    def test_lock_timeout_is_reported_and_writes_nothing(self, pg, monkeypatch):
        monkeypatch.setattr(repo, "LOCK_TIMEOUT_MS", 300)
        holder = pg.connect()
        tx = holder.begin()
        holder.execute(text("SELECT * FROM signal_streams WHERE stream_id = 1 FOR UPDATE"))
        try:
            with pytest.raises(LockTimeout):
                repo.submit_signal(pg, BASE, T0)
        finally:
            tx.rollback()
            holder.close()
        assert counts(pg) == dict.fromkeys(TABLES, 0)

    def test_unknown_commit_outcome_and_reconciliation(self, pg):
        boom = lose_connection_at_commit(pg, really_commit=False)
        with pytest.raises(CommitOutcomeUnknown):
            repo.submit_signal(pg, BASE, T0, operation_id="o")
        event.remove(pg, "commit", boom)
        assert repo.reconcile(pg, repo.submit_keys(BASE, T0, "o")).status is Found.NOT_FOUND
        boom = lose_connection_at_commit(pg, really_commit=True)
        with pytest.raises(CommitOutcomeUnknown):
            repo.submit_signal(pg, BASE, T0, operation_id="p")
        event.remove(pg, "commit", boom)
        found = repo.reconcile(pg, repo.submit_keys(BASE, T0, "p"))
        assert found.status is Found.FOUND and found.sequence == 0
        assert repo.submit_signal(pg, BASE, T0, operation_id="p").replayed
        assert count(pg, "signal_lifecycle_events") == 1

    def test_reconcile_is_read_only(self, pg):
        repo.submit_signal(pg, BASE, T0, operation_id="o")
        before = counts(pg), next_sequence(pg)
        assert repo.reconcile(pg, repo.submit_keys(BASE, T0, "o")).status is Found.FOUND
        assert repo.reconcile(pg, repo.submit_keys(BASE, T0 + 9, "o")).status is Found.NOT_FOUND
        assert (counts(pg), next_sequence(pg)) == before
        with pg.connect() as c:  # the same READ ONLY statement the repository issues refuses a write
            c.execute(text("SET TRANSACTION READ ONLY"))
            with pytest.raises(Exception, match="read-only"):
                c.execute(text("UPDATE signal_streams SET next_sequence = next_sequence"))

    def test_triggers_and_counter_integrity_through_the_repository(self, pg):
        repo.submit_signal(pg, BASE, T0)
        for sql in ("UPDATE signal_lifecycle_events SET detail = 'x'", "DELETE FROM signal_revisions",
                    "UPDATE signals SET strategy_version = 'x'", "TRUNCATE signal_lifecycle_events",
                    "UPDATE signal_streams SET next_sequence = 0"):
            with pytest.raises(Exception, match="append-only|update refused"), pg.begin() as c:
                c.execute(text(sql))
        with pg.begin() as c:
            c.execute(text("UPDATE signal_streams SET next_sequence = next_sequence + 1"))  # trigger allows forward
        with pytest.raises(CorruptHistory, match="next_sequence"):
            repo.submit_signal(pg, later(1), T0 + HOUR)
        assert count(pg, "signal_lifecycle_events") == 1

    def test_policy_change_audit(self, pg):
        repo.change_policy(pg, GROUP, P2.policy_hash, change_id="c1", actor="op", reason="widen")
        assert repo.change_policy(pg, GROUP, P2.policy_hash, change_id="c1", actor="op", reason="widen").replayed
        assert count(pg, "signal_policy_changes") == 1
