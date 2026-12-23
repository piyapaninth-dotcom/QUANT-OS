# ruff: noqa: S608  (test SQL is built only from constants in this file)
"""M4.9c: migration 0006 and the signal-persistence schema. Offline: disposable SQLite files only.

The PostgreSQL half of this file (`postgres_db`) is skipped locally without TEST_POSTGRES_URL and runs in CI. The
PostgreSQL trigger SQL is also rendered offline and inspected, but it is NOT executed on a developer machine.
"""
import argparse
import importlib.util
import io
import shutil

import pytest
from alembic import command
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, event, inspect, text
from sqlalchemy.exc import DBAPIError, IntegrityError

from tradeplat.db import Base, alembic_config

NEW = ["lifecycle_policies", "signal_streams", "signals", "signal_revisions", "signal_lifecycle_events",
       "signal_policy_changes"]
APPEND_ONLY = ["lifecycle_policies", "signals", "signal_revisions", "signal_lifecycle_events",
               "signal_policy_changes"]


NETWORK = {"network_deployment", "network_policy_snapshot", "network_authorization",
           "network_authorization_event"}  # added by 0007, after the 0006 this test is about


def h(char: str) -> str:
    return char * 64


SID, SID2, SID3 = h("1"), h("3"), h("5")
FP0, FP1, FP2 = h("2"), h("4"), h("6")
CONFIG = h("7")


def op_key(n: int) -> str:
    return f"{n:064x}"


# ---------- fixtures ----------

@pytest.fixture(scope="module")
def template(tmp_path_factory):
    path = tmp_path_factory.mktemp("sig") / "template.db"
    command.upgrade(alembic_config(f"sqlite:///{path}"), "head")
    return path


def make_engine(path, *, foreign_keys=True):
    engine = create_engine(f"sqlite:///{path}")
    if foreign_keys:
        @event.listens_for(engine, "connect")
        def pragma(dbapi_connection, _record):
            dbapi_connection.execute("PRAGMA foreign_keys=ON")
    return engine


@pytest.fixture
def db(template, tmp_path):
    path = tmp_path / "db.sqlite"
    shutil.copy(template, path)
    engine = make_engine(path)
    yield engine
    engine.dispose()


def insert(conn, table, row):
    cols = ", ".join(row)
    binds = ", ".join(f":{k}" for k in row)
    conn.execute(text(f"INSERT INTO {table} ({cols}) VALUES ({binds})"), row)


def run(engine, statement, params=None):
    with engine.begin() as c:
        return c.execute(text(statement), params or {})


def policy_row(**o):
    return {"policy_id": 1, "version": 1, "cooldown_bars": 0, "max_active": 1, "canonical_text": '{"v":1}',
            "policy_hash": h("a")} | o


def stream_row(**o):
    return {"stream_id": 1, "strategy_id": "momentum", "exchange": "binance", "symbol": "BTCUSDT", "timeframe": "1h",
            "policy_id": 1} | o


def signal_row(sid=SID, **o):
    return {"signal_id": sid, "stream_id": 1, "strategy_version": "1", "config_hash": CONFIG, "logical_key": None,
            "direction": "LONG", "decision_time_ms": 1000, "accepted_sequence": 0, "accepted_at_ms": 1000,
            "original_expires_at_ms": 9000, "policy_id": 1} | o


def revision_row(sid=SID, n=0, fp=FP0, **o):
    return {"signal_id": sid, "revision_no": n, "content_fingerprint": fp, "payload_schema": "signal-payload-v1",
            "payload_text": '{"schema":"signal-payload-v1"}', "payload_sha256": h("8"), "decision_time_ms": 1000} | o


def event_row(seq, kind, sid=SID, **o):
    base = {"stream_id": 1, "sequence": seq, "operation_key": op_key(seq), "kind": kind, "signal_id": sid,
            "known_signal_id": sid, "revision_no": None, "event_time_ms": 2000, "content_fingerprint": FP0,
            "expires_at_ms": None, "evidence_available_at_ms": None, "detail": "", "policy_id": None, "terminal": None}
    kinds = {
        "accepted": {"revision_no": 0, "event_time_ms": 1000, "expires_at_ms": 9000, "policy_id": 1},
        "revised": {"revision_no": 1, "content_fingerprint": FP1, "expires_at_ms": 9000},
        "invalidated": {"content_fingerprint": None, "evidence_available_at_ms": 1500, "terminal": 1},
        "expired": {"event_time_ms": 9000, "expires_at_ms": 9000, "terminal": 1},
        "suppressed_duplicate": {"expires_at_ms": 9000},
        "suppressed_cooldown": {"known_signal_id": None, "policy_id": 1, "expires_at_ms": 9000},
    }
    return base | kinds[kind] | o


def seed(engine):
    """Two policies, one stream, one accepted signal S1 (revision 0) with its ACCEPTED event at sequence 0."""
    with engine.begin() as c:
        insert(c, "lifecycle_policies", policy_row())
        insert(c, "lifecycle_policies", policy_row(policy_id=2, version=2, policy_hash=h("b"),
                                                   canonical_text='{"v":2}'))
        insert(c, "signal_streams", stream_row())
        insert(c, "signals", signal_row())
        insert(c, "signal_revisions", revision_row())
        insert(c, "signal_lifecycle_events", event_row(0, "accepted"))
        c.execute(text("UPDATE signal_streams SET next_sequence = 1 WHERE stream_id = 1"))


@pytest.fixture
def seeded(db):
    seed(db)
    return db


def refused(engine, table, row, match=None):
    with pytest.raises(IntegrityError, match=match), engine.begin() as c:
        insert(c, table, row)


# ---------- migration shape ----------

def test_0006_follows_0005_and_is_the_only_head():
    scripts = ScriptDirectory.from_config(alembic_config())
    assert scripts.get_revision("0006").down_revision == "0005"
    for rev in ("0007", "0008"):  # both follow 0006; 0009 joins them
        assert scripts.get_revision(rev).down_revision == "0006"
    assert scripts.get_heads() == ["0009"]


def test_tables_and_columns_match_the_models(db):
    insp = inspect(db)
    assert set(NEW) <= set(insp.get_table_names())
    for table in NEW:
        model = Base.metadata.tables[table]
        assert [c["name"] for c in insp.get_columns(table)] == [c.name for c in model.columns], table
        nullable = {c["name"]: c["nullable"] for c in insp.get_columns(table)}
        assert nullable == {c.name: c.nullable for c in model.columns}, table


def test_check_constraints_in_the_database_equal_the_models(db):
    """Alembic does not compare CHECKs, so compare them here (SQLite keeps the DDL text as written)."""
    insp = inspect(db)

    def norm(sql):
        return " ".join(str(sql).split()).replace("( ", "(").replace(" )", ")")

    for table in NEW:
        model = {str(c.name): norm(c.sqltext) for c in Base.metadata.tables[table].constraints
                 if c.__class__.__name__ == "CheckConstraint"}
        real = {c["name"]: norm(c["sqltext"]) for c in insp.get_check_constraints(table)}
        assert real == model, table


def test_keys_uniques_and_foreign_keys(db):
    insp = inspect(db)
    assert insp.get_pk_constraint("signal_lifecycle_events")["constrained_columns"] == ["stream_id", "sequence"]
    assert insp.get_pk_constraint("signal_revisions")["constrained_columns"] == ["signal_id", "revision_no"]
    uniques = {t: {u["name"] for u in insp.get_unique_constraints(t)} for t in NEW}
    assert "uq_signal_lifecycle_events_operation_key" in uniques["signal_lifecycle_events"]
    assert "uq_signal_lifecycle_events_signal_terminal" in uniques["signal_lifecycle_events"]
    assert "uq_signal_lifecycle_events_signal_revision" in uniques["signal_lifecycle_events"]
    assert uniques["signal_revisions"] == set()  # content may repeat (A, B, A); revision_no (the PK) is unique
    assert "uq_signal_streams_group" in uniques["signal_streams"]
    assert {"uq_lifecycle_policies_policy_hash", "uq_lifecycle_policies_version"} <= uniques["lifecycle_policies"]
    fks = {(f["referred_table"], tuple(f["constrained_columns"])) for f in
           insp.get_foreign_keys("signal_lifecycle_events")}
    assert fks == {("signal_streams", ("stream_id",)), ("signals", ("known_signal_id",)),
                   ("signal_revisions", ("signal_id", "revision_no")), ("lifecycle_policies", ("policy_id",))}


def test_existing_tables_are_unchanged_by_0006(tmp_path):
    url = f"sqlite:///{tmp_path / 'old.db'}"
    cfg = alembic_config(url)
    command.upgrade(cfg, "0005")

    def snapshot():
        engine = create_engine(url)
        try:
            insp = inspect(engine)
            journal = {t for t in insp.get_table_names() if t.startswith("paper_journal_")}  # 0008, not 0006
            names = sorted(set(insp.get_table_names()) - {"alembic_version"} - set(NEW) - NETWORK - journal)
            return {t: ([(c["name"], str(c["type"]), c["nullable"]) for c in insp.get_columns(t)],
                        sorted(u["name"] for u in insp.get_unique_constraints(t)),
                        sorted(c["name"] for c in insp.get_check_constraints(t)),
                        sorted(i["name"] for i in insp.get_indexes(t))) for t in names}
        finally:
            engine.dispose()

    before = snapshot()
    command.upgrade(cfg, "head")
    assert snapshot() == before and len(before) == 11


# ---------- the happy path and the mutable stream counter ----------

def test_a_full_valid_history_is_accepted(seeded):
    with seeded.begin() as c:
        insert(c, "signal_revisions", revision_row(n=1, fp=FP1))
        insert(c, "signal_lifecycle_events", event_row(1, "revised"))
        insert(c, "signal_lifecycle_events", event_row(2, "suppressed_duplicate"))
        insert(c, "signal_lifecycle_events", event_row(3, "suppressed_cooldown", sid=SID2))
        insert(c, "signal_lifecycle_events", event_row(4, "invalidated"))
        c.execute(text("UPDATE signal_streams SET next_sequence = 5 WHERE stream_id = 1"))
    assert run(seeded, "SELECT COUNT(*) FROM signal_lifecycle_events").scalar_one() == 5
    assert run(seeded, "SELECT recorded_at IS NOT NULL FROM signal_lifecycle_events WHERE sequence = 0").scalar_one()
    with seeded.begin() as c:  # a second signal that expires on its own is also fine
        insert(c, "signals", signal_row(SID3, accepted_sequence=5, accepted_at_ms=1000))
        insert(c, "signal_revisions", revision_row(SID3, fp=FP2))
        insert(c, "signal_lifecycle_events", event_row(5, "accepted", sid=SID3, content_fingerprint=FP2))
        insert(c, "signal_lifecycle_events", event_row(6, "expired", sid=SID3, content_fingerprint=FP2))
    assert run(seeded, "SELECT COUNT(*) FROM signal_lifecycle_events").scalar_one() == 7


def test_the_stream_counter_moves_forward_only(seeded):
    run(seeded, "UPDATE signal_streams SET next_sequence = 7, updated_at = CURRENT_TIMESTAMP WHERE stream_id = 1")
    assert run(seeded, "SELECT next_sequence FROM signal_streams").scalar_one() == 7
    with pytest.raises(IntegrityError, match="signal_streams update refused"):
        run(seeded, "UPDATE signal_streams SET next_sequence = 6 WHERE stream_id = 1")
    for column, value in (("strategy_id", "'other'"), ("exchange", "'bybit'"), ("symbol", "'ETHUSDT'"),
                          ("timeframe", "'4h'"), ("stream_id", "9"), ("created_at", "'2000-01-01'")):
        with pytest.raises(IntegrityError, match="signal_streams update refused"):
            run(seeded, f"UPDATE signal_streams SET {column} = {value} WHERE stream_id = 1")
    with pytest.raises(IntegrityError, match="never deleted"):
        run(seeded, "DELETE FROM signal_streams")


# ---------- constraints ----------

POLICY_BAD = [
    dict(version=0), dict(version=-1), dict(cooldown_bars=-1), dict(max_active=0), dict(canonical_text=""),
    dict(policy_hash="a" * 63), dict(policy_hash="A" * 64), dict(policy_hash=None), dict(version=None),
    dict(policy_hash=h("b")),  # duplicate of a seeded hash
    dict(version=1),  # duplicate version
]


@pytest.mark.parametrize("override", POLICY_BAD, ids=[str(i) for i in range(len(POLICY_BAD))])
def test_policy_constraints(seeded, override):
    row = policy_row(policy_id=3, version=3, policy_hash=h("c")) | override
    refused(seeded, "lifecycle_policies", row)


STREAM_BAD = [
    dict(timeframe="2h"), dict(timeframe=""), dict(strategy_id=" "), dict(exchange=""), dict(symbol=" "),
    dict(next_sequence=-1), dict(policy_change_count=-1), dict(policy_id=99), dict(strategy_id=None),
]


@pytest.mark.parametrize("override", STREAM_BAD, ids=[str(i) for i in range(len(STREAM_BAD))])
def test_stream_constraints(seeded, override):
    refused(seeded, "signal_streams", stream_row(stream_id=2, symbol="ETHUSDT") | override)


def test_duplicate_stream_group_is_refused(seeded):
    refused(seeded, "signal_streams", stream_row(stream_id=2), "UNIQUE")


SIGNAL_BAD = [
    dict(direction="SHORT"), dict(direction="long"), dict(direction=None), dict(signal_id="x"),
    dict(signal_id="A" * 64), dict(config_hash="a" * 63), dict(strategy_version=" "), dict(logical_key="  "),
    dict(original_expires_at_ms=1000), dict(original_expires_at_ms=999), dict(accepted_at_ms=999),
    dict(decision_time_ms=-1, accepted_at_ms=0, original_expires_at_ms=5), dict(accepted_sequence=-1),
    dict(stream_id=99), dict(policy_id=99), dict(accepted_sequence=0),  # the acceptance slot is taken by SID
    dict(original_expires_at_ms=None), dict(decision_time_ms=None),
]


@pytest.mark.parametrize("override", SIGNAL_BAD, ids=[str(i) for i in range(len(SIGNAL_BAD))])
def test_signal_constraints(seeded, override):
    refused(seeded, "signals", signal_row(SID2, accepted_sequence=5) | override)


def test_acceptance_may_come_after_the_decision_and_a_logical_key_is_optional(seeded):
    with seeded.begin() as c:
        insert(c, "signals", signal_row(SID2, accepted_sequence=5, accepted_at_ms=1500,
                                        logical_key="breakout:up:1:2:3"))


REVISION_BAD = [
    dict(payload_schema="signal-payload-v2"), dict(payload_schema=""), dict(payload_sha256="a" * 63),
    dict(payload_sha256="Z" * 64), dict(content_fingerprint="a" * 63), dict(payload_text=""),
    dict(payload_text="x" * 1_048_577), dict(revision_no=-1), dict(decision_time_ms=-1), dict(signal_id=SID2),
    dict(payload_text=None), dict(content_fingerprint=None),
    dict(revision_no=0, content_fingerprint=FP1),  # revision 0 exists
]


@pytest.mark.parametrize("override", REVISION_BAD, ids=[str(i) for i in range(len(REVISION_BAD))])
def test_revision_constraints(seeded, override):
    refused(seeded, "signal_revisions", revision_row(n=1, fp=FP1) | override)


def test_content_may_repeat_but_a_revision_number_may_not(seeded):
    with seeded.begin() as c:  # A (0), B (1), A again (2): three immutable rows, one fingerprint twice
        insert(c, "signal_revisions", revision_row(n=1, fp=FP1))
        insert(c, "signal_revisions", revision_row(n=2, fp=FP0))
    twice = run(seeded, "SELECT COUNT(*) FROM signal_revisions WHERE content_fingerprint = :f", {"f": FP0})
    assert twice.scalar_one() == 2
    refused(seeded, "signal_revisions", revision_row(n=2, fp=FP2), "UNIQUE")  # revision numbers stay unique
    with seeded.begin() as c:
        insert(c, "signal_lifecycle_events", event_row(1, "revised", revision_no=1))
        insert(c, "signal_lifecycle_events", event_row(2, "revised", revision_no=2, content_fingerprint=FP0))
    again = event_row(3, "revised", revision_no=2, content_fingerprint=FP0)
    refused(seeded, "signal_lifecycle_events", again, "UNIQUE")


def test_the_largest_allowed_payload_is_stored_exactly(seeded):
    payload = "x" * 1_048_576
    with seeded.begin() as c:
        insert(c, "signal_revisions", revision_row(n=1, fp=FP1, payload_text=payload))
    assert run(seeded, "SELECT payload_text FROM signal_revisions WHERE revision_no = 1").scalar_one() == payload


# Each override must be refused; the NULL cases are the ones a careless CHECK lets through.
EVENT_BAD = [
    ("kind_unknown", 1, "accepted", dict(kind="deleted")),
    ("kind_null", 1, "accepted", dict(kind=None)),
    ("accepted_without_revision", 1, "accepted", dict(revision_no=None)),
    ("accepted_revision_1", 1, "accepted", dict(revision_no=1)),
    ("revised_revision_0", 1, "revised", dict(revision_no=0)),
    ("revised_without_revision", 1, "revised", dict(revision_no=None)),
    ("suppression_with_revision", 1, "suppressed_duplicate", dict(revision_no=1)),
    ("invalidated_without_evidence", 1, "invalidated", dict(evidence_available_at_ms=None)),
    ("evidence_on_expired", 1, "expired", dict(evidence_available_at_ms=100)),
    ("evidence_after_event", 1, "invalidated", dict(evidence_available_at_ms=2001)),
    ("evidence_negative", 1, "invalidated", dict(evidence_available_at_ms=-1)),
    ("invalidated_without_terminal", 1, "invalidated", dict(terminal=None)),
    ("terminal_zero", 1, "invalidated", dict(terminal=0)),
    ("expired_without_terminal", 1, "expired", dict(terminal=None)),
    ("terminal_on_revised", 1, "revised", dict(terminal=1)),
    ("suppression_without_known_signal", 1, "suppressed_duplicate", dict(known_signal_id=None)),
    ("known_differs_from_signal", 1, "suppressed_duplicate", dict(known_signal_id=SID2)),
    ("cooldown_with_known_signal", 1, "suppressed_cooldown", dict(known_signal_id=SID, signal_id=SID)),
    ("accepted_without_policy", 1, "accepted", dict(policy_id=None)),
    ("policy_on_revised", 1, "revised", dict(policy_id=1)),
    ("cooldown_without_policy", 1, "suppressed_cooldown", dict(policy_id=None)),
    ("accepted_without_fingerprint", 1, "accepted", dict(content_fingerprint=None)),
    ("revised_without_fingerprint", 1, "revised", dict(content_fingerprint=None)),
    ("short_fingerprint", 1, "suppressed_duplicate", dict(content_fingerprint="a" * 63)),
    ("accepted_without_expiry", 1, "accepted", dict(expires_at_ms=None)),
    ("accepted_expiring_before_event", 1, "accepted", dict(expires_at_ms=1000)),
    ("revised_at_expiry", 1, "revised", dict(event_time_ms=9000)),
    ("zero_expiry_on_suppression", 1, "suppressed_duplicate", dict(expires_at_ms=0)),
    ("detail_too_long", 1, "suppressed_duplicate", dict(detail="x" * 501)),
    ("negative_sequence", 1, "suppressed_duplicate", dict(sequence=-1)),
    ("negative_time", 1, "suppressed_duplicate", dict(event_time_ms=-1)),
    ("bad_operation_key", 1, "suppressed_duplicate", dict(operation_key="x")),
    ("uppercase_operation_key", 1, "suppressed_duplicate", dict(operation_key="A" * 64)),
    ("bad_signal_id", 1, "suppressed_duplicate", dict(signal_id="x", known_signal_id="x")),
    ("unknown_stream", 1, "suppressed_duplicate", dict(stream_id=99)),
    ("unknown_known_signal", 1, "suppressed_duplicate", dict(signal_id=SID3, known_signal_id=SID3)),
    ("missing_revision_reference", 1, "revised", dict(revision_no=7)),  # no such revision row
    ("duplicate_operation_key", 1, "suppressed_duplicate", dict(operation_key=op_key(0))),
    ("duplicate_stream_sequence", 0, "suppressed_duplicate", dict(operation_key=op_key(50))),
    ("second_acceptance_of_a_signal", 4, "accepted", dict(event_time_ms=1000)),
    ("unknown_policy", 1, "suppressed_cooldown", dict(policy_id=99)),
]


@pytest.mark.parametrize("name,seq,kind,override", EVENT_BAD, ids=[b[0] for b in EVENT_BAD])
def test_event_constraints(seeded, name, seq, kind, override):
    with seeded.begin() as c:  # revision 1 exists, so only the intended defect can be the reason
        insert(c, "signal_revisions", revision_row(n=1, fp=FP1))
    refused(seeded, "signal_lifecycle_events", event_row(seq, kind) | override)


def test_each_bad_event_is_refused_for_its_own_reason(seeded):
    """A valid event with no override is accepted, so the table above tests the override and nothing else."""
    with seeded.begin() as c:
        insert(c, "signal_revisions", revision_row(n=1, fp=FP1))
        for seq, kind in enumerate(("revised", "suppressed_duplicate", "suppressed_cooldown"), start=1):
            insert(c, "signal_lifecycle_events", event_row(seq, kind, sid=SID2 if kind.endswith("cooldown") else SID))
        insert(c, "signal_lifecycle_events", event_row(4, "invalidated"))


def test_two_terminal_events_for_one_signal_are_refused(seeded):
    with seeded.begin() as c:
        insert(c, "signal_lifecycle_events", event_row(1, "invalidated"))
    refused(seeded, "signal_lifecycle_events", event_row(2, "expired"), "UNIQUE")
    refused(seeded, "signal_lifecycle_events", event_row(3, "invalidated"), "UNIQUE")


def test_a_revision_can_be_recorded_only_once(seeded):
    with seeded.begin() as c:
        insert(c, "signal_revisions", revision_row(n=1, fp=FP1))
        insert(c, "signal_lifecycle_events", event_row(1, "revised"))
    refused(seeded, "signal_lifecycle_events", event_row(2, "revised"), "UNIQUE")


def test_unrelated_signals_do_not_conflict_on_terminal_or_acceptance(seeded):
    with seeded.begin() as c:
        insert(c, "signals", signal_row(SID2, accepted_sequence=1))
        insert(c, "signal_revisions", revision_row(SID2, fp=FP2))
        insert(c, "signal_lifecycle_events", event_row(1, "accepted", sid=SID2, content_fingerprint=FP2))
        insert(c, "signal_lifecycle_events", event_row(2, "invalidated"))
        insert(c, "signal_lifecycle_events", event_row(3, "invalidated", sid=SID2, content_fingerprint=None))


def test_the_null_trap_is_real_and_these_checks_avoid_it(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'trap.db'}")
    with engine.begin() as c:
        c.execute(text("CREATE TABLE trap (kind TEXT, n INTEGER, CHECK (kind = 'a' AND n = 0))"))
        c.execute(text("INSERT INTO trap VALUES ('a', NULL)"))  # NULL makes the CHECK NULL, and NULL passes
        assert c.execute(text("SELECT COUNT(*) FROM trap")).scalar_one() == 1
    engine.dispose()


# ---------- append-only ----------

@pytest.mark.parametrize("table", APPEND_ONLY)
def test_update_and_delete_are_refused(seeded, table):
    if table == "signal_policy_changes":
        run(seeded, CHANGE, {"id": "c1", "no": 1, "prev": 1, "new": 2})
    column = {"lifecycle_policies": "cooldown_bars", "signals": "strategy_version", "signal_revisions": "payload_text",
              "signal_lifecycle_events": "detail", "signal_policy_changes": "reason"}[table]
    value = "5" if table == "lifecycle_policies" else "'changed'"
    with pytest.raises(IntegrityError, match="append-only - UPDATE refused"):
        run(seeded, f"UPDATE {table} SET {column} = {value}")
    with pytest.raises(IntegrityError, match="append-only - DELETE refused"):
        run(seeded, f"DELETE FROM {table}")
    assert run(seeded, f"SELECT COUNT(*) FROM {table}").scalar_one() >= 1  # nothing was changed or removed


def test_an_update_that_changes_nothing_is_still_refused(seeded):
    with pytest.raises(IntegrityError, match="append-only"):
        run(seeded, "UPDATE signal_revisions SET payload_text = payload_text")


# ---------- audited policy changes ----------

CHANGE = ("INSERT INTO signal_policy_changes (change_id, stream_id, change_no, previous_policy_id, new_policy_id, "
          "actor, reason) VALUES (:id, 1, :no, :prev, :new, 'operator', 'raise the limit')")


def test_a_policy_change_needs_its_audit_row_first(seeded):
    with pytest.raises(IntegrityError, match="policy change|update refused"):
        run(seeded, "UPDATE signal_streams SET policy_id = 2, policy_change_count = 1 WHERE stream_id = 1")
    with seeded.begin() as c:
        c.execute(text(CHANGE), {"id": "c1", "no": 1, "prev": 1, "new": 2})
        c.execute(text("UPDATE signal_streams SET policy_id = 2, policy_change_count = 1 WHERE stream_id = 1"))
    assert run(seeded, "SELECT policy_id, policy_change_count FROM signal_streams").one() == (2, 1)
    assert run(seeded, "SELECT changed_at IS NOT NULL FROM signal_policy_changes").scalar_one()


def test_a_policy_change_must_match_its_audit_row_exactly(seeded):
    with seeded.begin() as c:
        c.execute(text(CHANGE), {"id": "c1", "no": 1, "prev": 1, "new": 2})
    for sql in ("UPDATE signal_streams SET policy_id = 2",  # count not advanced
                "UPDATE signal_streams SET policy_id = 2, policy_change_count = 2",  # wrong number
                "UPDATE signal_streams SET policy_change_count = 1",  # count moved without a policy change
                "UPDATE signal_streams SET policy_id = 1, policy_change_count = 1"):
        with pytest.raises(IntegrityError):
            run(seeded, sql)
    with seeded.begin() as c:
        c.execute(text("UPDATE signal_streams SET policy_id = 2, policy_change_count = 1"))
    with pytest.raises(IntegrityError):  # the audit row was consumed: the same change cannot be replayed
        run(seeded, "UPDATE signal_streams SET policy_id = 1, policy_change_count = 2")


def test_audit_rows_must_be_the_next_change_of_their_stream(seeded):
    for params in ({"id": "c1", "no": 2, "prev": 1, "new": 2},  # skips change 1
                   {"id": "c1", "no": 1, "prev": 2, "new": 1},  # previous is not the current policy
                   {"id": "c1", "no": 0, "prev": 1, "new": 2},
                   {"id": "c1", "no": 1, "prev": 1, "new": 1}):  # the same policy is not a change
        with pytest.raises(IntegrityError):
            run(seeded, CHANGE, params)
    for actor, reason in ((" ", "why"), ("op", "")):
        with pytest.raises(IntegrityError):
            run(seeded, "INSERT INTO signal_policy_changes (change_id, stream_id, change_no, previous_policy_id, "
                        "new_policy_id, actor, reason) VALUES ('c1', 1, 1, 1, 2, :a, :r)", {"a": actor, "r": reason})
    run(seeded, CHANGE, {"id": "c1", "no": 1, "prev": 1, "new": 2})
    with pytest.raises(IntegrityError):  # the caller-supplied change id is unique: a retry is recognised
        run(seeded, CHANGE, {"id": "c1", "no": 1, "prev": 1, "new": 2})


# ---------- downgrade safety ----------

def migrate_with_data(tmp_path):
    path = tmp_path / "d.db"
    url = f"sqlite:///{path}"
    command.upgrade(alembic_config(url), "head")
    engine = make_engine(path)
    seed(engine)
    engine.dispose()
    return url


def test_downgrade_of_a_database_with_signal_history_is_refused(tmp_path):
    url = migrate_with_data(tmp_path)
    with pytest.raises(RuntimeError, match="refusing to downgrade 0006"):
        command.downgrade(alembic_config(url), "0005")
    engine = create_engine(url)
    assert inspect(engine).has_table("signals")
    with engine.connect() as c:
        assert c.execute(text("SELECT COUNT(*) FROM signal_lifecycle_events")).scalar_one() == 1
        assert c.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == "0006"
    engine.dispose()


def test_confirmed_downgrade_erases_only_the_signal_tables(tmp_path):
    url = migrate_with_data(tmp_path)
    cfg = alembic_config(url)
    cfg.cmd_opts = argparse.Namespace(x=["confirm_erase_signal_history=yes"])
    command.downgrade(cfg, "0005")
    engine = create_engine(url)
    names = set(inspect(engine).get_table_names())
    engine.dispose()
    assert not (set(NEW) & names) and {"candles", "worker_lease", "provider_state_audit"} <= names
    command.upgrade(alembic_config(url), "head")  # and the upgrade works again, empty


def test_downgrade_of_an_empty_schema_needs_no_confirmation(tmp_path):
    url = f"sqlite:///{tmp_path / 'e.db'}"
    command.upgrade(alembic_config(url), "head")
    command.downgrade(alembic_config(url), "0005")
    engine = create_engine(url)
    assert not (set(NEW) & set(inspect(engine).get_table_names()))
    engine.dispose()


def test_the_wrong_confirmation_value_does_not_count(tmp_path):
    url = migrate_with_data(tmp_path)
    cfg = alembic_config(url)
    cfg.cmd_opts = argparse.Namespace(x=["confirm_erase_signal_history=true"])
    with pytest.raises(RuntimeError, match="refusing"):
        command.downgrade(cfg, "0005")


# ---------- SQLite limits and offline PostgreSQL rendering ----------

def test_sqlite_enforces_foreign_keys_only_when_asked(template, tmp_path):
    path = tmp_path / "fk.sqlite"
    shutil.copy(template, path)
    loose = make_engine(path, foreign_keys=False)
    with loose.begin() as c:  # SQLite default: dangling references are accepted. PostgreSQL always refuses them.
        insert(c, "signals", signal_row(SID, stream_id=77, policy_id=88))
    loose.dispose()


def render_postgres() -> str:
    cfg = alembic_config("postgresql+psycopg://user:pw@localhost/none")  # never connected: offline SQL only
    cfg.output_buffer = io.StringIO()
    command.upgrade(cfg, "0005:0006", sql=True)
    return cfg.output_buffer.getvalue()


def test_postgres_ddl_is_rendered_with_every_protection():
    sql = render_postgres()
    for table in APPEND_ONLY:
        assert f"CREATE TRIGGER trg_{table}_no_change BEFORE UPDATE OR DELETE ON {table}" in sql
        assert f"CREATE TRIGGER trg_{table}_no_truncate BEFORE TRUNCATE ON {table}" in sql
    assert "CREATE TRIGGER trg_signal_streams_no_truncate BEFORE TRUNCATE ON signal_streams" in sql
    assert "CREATE TRIGGER trg_signal_streams_guard BEFORE UPDATE OR DELETE ON signal_streams" in sql
    assert "CREATE TRIGGER trg_signal_policy_changes_guard BEFORE INSERT ON signal_policy_changes" in sql
    assert sql.count("CREATE FUNCTION") == 3 and "LANGUAGE plpgsql" in sql
    assert "stream_id SERIAL NOT NULL" in sql and "payload_text TEXT NOT NULL" in sql
    for line in (ln for ln in sql.splitlines() if ln.startswith("CREATE FUNCTION")):
        assert ":" not in line and "%" not in line  # SQLAlchemy and psycopg would read these as parameters
    assert sql.count("CREATE TABLE") == 6 and "DROP" not in sql and "ALTER" not in sql


def test_an_unsupported_dialect_gets_no_tables_without_triggers():
    spec = importlib.util.spec_from_file_location("m0006", "migrations/versions/0006_signal_persistence.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    with pytest.raises(RuntimeError, match="no trigger definitions"):
        module._create_triggers("mysql")


# ---------- PostgreSQL (CI only) ----------

class TestPostgres:
    """Runs against the PostgreSQL 16 service in CI. Skipped locally without TEST_POSTGRES_URL."""

    def prepare(self, url):
        engine = create_engine(url)
        seed(engine)
        return engine

    def test_history_constraints_and_append_only(self, postgres_db):
        engine = self.prepare(postgres_db)
        try:
            with pytest.raises(DBAPIError, match="append-only"):
                run(engine, "UPDATE signal_revisions SET payload_text = 'x'")
            with pytest.raises(DBAPIError, match="append-only"):
                run(engine, "DELETE FROM signal_lifecycle_events")
            with pytest.raises(DBAPIError, match="append-only"):
                run(engine, "TRUNCATE signal_lifecycle_events")
            with pytest.raises(DBAPIError, match="append-only"):
                run(engine, "TRUNCATE signals CASCADE")
            with pytest.raises(DBAPIError, match="never deleted"):
                run(engine, "DELETE FROM signal_streams")
            with pytest.raises(DBAPIError, match="update refused"):
                run(engine, "UPDATE signal_streams SET next_sequence = 0")
            run(engine, "UPDATE signal_streams SET next_sequence = 9")
            for table, row in (("signals", signal_row(SID2, accepted_sequence=5, direction="SHORT")),
                               ("signal_lifecycle_events", event_row(1, "accepted", policy_id=None)),
                               ("signal_lifecycle_events", event_row(1, "invalidated", terminal=None)),
                               ("signal_lifecycle_events", event_row(1, "suppressed_duplicate", known_signal_id=None)),
                               ("signal_revisions", revision_row(n=1, fp=FP1, payload_schema="v2"))):
                with pytest.raises(IntegrityError), engine.begin() as c:
                    insert(c, table, row)
            with pytest.raises(IntegrityError), engine.begin() as c:  # foreign keys are always enforced here
                insert(c, "signals", signal_row(SID3, stream_id=77, accepted_sequence=6))
            with engine.begin() as c:
                insert(c, "signal_lifecycle_events", event_row(1, "invalidated"))
            with pytest.raises(IntegrityError), engine.begin() as c:
                insert(c, "signal_lifecycle_events", event_row(2, "expired"))  # a second terminal event
        finally:
            engine.dispose()

    def test_policy_change_audit_and_downgrade_guard(self, postgres_db):
        engine = self.prepare(postgres_db)
        try:
            with pytest.raises(DBAPIError, match="policy change refused|update refused"):
                run(engine, "UPDATE signal_streams SET policy_id = 2, policy_change_count = 1")
            with engine.begin() as c:
                c.execute(text(CHANGE), {"id": "c1", "no": 1, "prev": 1, "new": 2})
                c.execute(text("UPDATE signal_streams SET policy_id = 2, policy_change_count = 1"))
            with pytest.raises(DBAPIError):
                run(engine, CHANGE, {"id": "c2", "no": 5, "prev": 2, "new": 1})
            with pytest.raises(RuntimeError, match="refusing to downgrade 0006"):
                command.downgrade(alembic_config(postgres_db), "0005")
        finally:
            engine.dispose()
