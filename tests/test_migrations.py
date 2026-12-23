"""Migrations: round trip, no drift from the models, one linear history, data kept, unmigrated DB refused.

Runs on SQLite always, and on PostgreSQL when TEST_POSTGRES_URL is set (CI provides PostgreSQL 16).
"""
import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import DBAPIError, IntegrityError

from tradeplat.api.main import create_app
from tradeplat.core.config import Settings
from tradeplat.db import Base, alembic_config

BASELINE_TABLES = {"audit_log", "risk_decisions", "system_state"}  # revision 0001 (Milestone 1)
MARKET_TABLES = {"candles", "market_symbols", "tickers", "sync_state", "market_data_issues"}  # revision 0002
SIGNAL_TABLES = {"lifecycle_policies", "signal_streams", "signals", "signal_revisions", "signal_lifecycle_events",
                 "signal_policy_changes"}  # revision 0006
NETWORK_TABLES = {"network_deployment", "network_policy_snapshot", "network_authorization",
                  "network_authorization_event"}  # revision 0007
JOURNAL_TABLES = {"paper_journal_head", "paper_journal_entries", "paper_journal_evidence", "paper_journal_conflicts"}
TABLES = (BASELINE_TABLES | MARKET_TABLES | {"worker_lease", "provider_state", "provider_state_audit"}
          | SIGNAL_TABLES | NETWORK_TABLES
          | JOURNAL_TABLES)  # 0003-0008


def tables(url):
    engine = create_engine(url)
    try:
        return set(inspect(engine).get_table_names()) - {"alembic_version"}
    finally:
        engine.dispose()


def head():
    return ScriptDirectory.from_config(alembic_config()).get_current_head()


def test_single_linear_history():
    assert len(ScriptDirectory.from_config(alembic_config()).get_heads()) == 1


def test_upgrade_downgrade_round_trip(empty_db):
    cfg = alembic_config(empty_db)
    command.upgrade(cfg, "head")
    assert tables(empty_db) == TABLES
    command.downgrade(cfg, "base")
    assert tables(empty_db) == set()
    command.upgrade(cfg, "head")
    assert tables(empty_db) == TABLES


def test_models_match_migrations(empty_db):
    # Fails if someone changes tradeplat/db.py without writing a migration.
    command.upgrade(alembic_config(empty_db), "head")
    engine = create_engine(empty_db)
    try:
        with engine.connect() as c:
            assert compare_metadata(MigrationContext.configure(c, opts={"compare_type": True}), Base.metadata) == []
    finally:
        engine.dispose()


def test_upgrade_again_keeps_data(empty_db):
    cfg = alembic_config(empty_db)
    command.upgrade(cfg, "head")
    engine = create_engine(empty_db)
    try:
        with engine.begin() as c:
            c.execute(text("INSERT INTO audit_log (at, actor, action, detail) "
                           "VALUES (CURRENT_TIMESTAMP, 'test', 'keep_me', '{}')"))
        command.upgrade(cfg, "head")  # already at head: must be a no-op
        with engine.connect() as c:
            assert c.execute(text("SELECT count(*) FROM audit_log WHERE action = 'keep_me'")).scalar() == 1
            assert MigrationContext.configure(c).get_current_revision() == head()
    finally:
        engine.dispose()


def test_app_refuses_unmigrated_database(empty_db):
    s = Settings(_env_file=None, app_env="test", database_url=empty_db)
    with pytest.raises(RuntimeError, match="alembic upgrade head"), TestClient(create_app(s)):
        pass


def test_app_starts_on_migrated_database(db_url):
    with TestClient(create_app(Settings(_env_file=None, app_env="test", database_url=db_url))) as c:
        assert c.get("/health").json()["status"] == "ok"


# --- revision 0002 (Milestone 2.1) ---

def test_market_tables_arrive_with_0002_and_leave_with_its_downgrade(empty_db):
    cfg = alembic_config(empty_db)
    command.upgrade(cfg, "0001")
    assert tables(empty_db) == BASELINE_TABLES
    command.upgrade(cfg, "0002")
    assert tables(empty_db) == BASELINE_TABLES | MARKET_TABLES
    command.downgrade(cfg, "0001")
    assert tables(empty_db) == BASELINE_TABLES


def test_upgrading_a_milestone_1_database_keeps_its_data(empty_db):
    """A database created by Milestone 1 (revision 0001) with real rows survives the upgrade, both ways."""
    cfg = alembic_config(empty_db)
    command.upgrade(cfg, "0001")
    engine = create_engine(empty_db)
    try:
        with engine.begin() as c:
            c.execute(text("INSERT INTO audit_log (at, actor, action, detail) "
                           "VALUES (CURRENT_TIMESTAMP, 'local-operator', 'm1_row', '{}')"))
            c.execute(text("INSERT INTO system_state (id, kill_switch, kill_switch_reason, updated_at) "
                           "VALUES (1, true, 'm1 reason', CURRENT_TIMESTAMP)"))
        command.upgrade(cfg, "head")
        assert tables(empty_db) == TABLES
        with engine.connect() as c:
            assert c.execute(text("SELECT count(*) FROM audit_log WHERE action = 'm1_row'")).scalar() == 1
            assert c.execute(text("SELECT kill_switch_reason FROM system_state WHERE id = 1")).scalar() == "m1 reason"
        command.downgrade(cfg, "0001")  # removes only the market data
        with engine.connect() as c:
            assert c.execute(text("SELECT count(*) FROM audit_log WHERE action = 'm1_row'")).scalar() == 1
    finally:
        engine.dispose()


def test_app_refuses_a_database_still_at_revision_0001(empty_db):
    url = empty_db
    command.upgrade(alembic_config(url), "0001")
    s = Settings(_env_file=None, app_env="test", database_url=url)
    with pytest.raises(RuntimeError, match=r"revision 0001.*alembic upgrade head"), TestClient(create_app(s)):
        pass


def test_startup_never_migrates_by_itself(empty_db):
    url = empty_db
    command.upgrade(alembic_config(url), "0001")
    s = Settings(_env_file=None, app_env="test", database_url=url)
    with pytest.raises(RuntimeError), TestClient(create_app(s)):
        pass
    assert tables(url) == BASELINE_TABLES  # still exactly as it was: the failed start changed nothing


def test_market_tables_have_the_planned_keys_and_constraints(migrated_db):
    engine = create_engine(migrated_db)
    try:
        insp = inspect(engine)
        pk = {t: insp.get_pk_constraint(t)["constrained_columns"] for t in MARKET_TABLES}
        assert pk["candles"] == ["exchange", "symbol", "timeframe", "open_time_ms"]
        assert pk["market_symbols"] == pk["tickers"] == ["exchange", "symbol"]
        assert pk["sync_state"] == ["exchange", "symbol", "timeframe"]
        assert pk["market_data_issues"] == ["id"]
        assert {c["name"] for c in insp.get_unique_constraints("market_data_issues")} == {
            "uq_market_data_issues_fingerprint"}
        assert {c["name"] for c in insp.get_check_constraints("candles")} == {
            "ck_candles_open_time_nonneg", "ck_candles_revision_positive"}
    finally:
        engine.dispose()


# --- revision 0003 (Milestone 2.3b) ---

LEASE_ROWS = text("SELECT name, holder_id, fencing_token, expires_at FROM worker_lease")


def test_0003_adds_one_free_lease_row_and_its_downgrade_removes_only_the_lease(empty_db):
    cfg = alembic_config(empty_db)
    command.upgrade(cfg, "0002")
    engine = create_engine(empty_db)
    try:
        with engine.begin() as c:
            c.execute(text("INSERT INTO sync_state (exchange, symbol, timeframe, consecutive_failures) "
                           "VALUES ('binance', 'BTCUSDT', '1h', 0)"))
        command.upgrade(cfg, "0003")
        with engine.begin() as c:
            assert c.execute(LEASE_ROWS).all() == [("market_sync", None, 0, None)]
            c.execute(text("UPDATE worker_lease SET fencing_token = 7"))
        command.downgrade(cfg, "0002")
        assert tables(empty_db) == BASELINE_TABLES | MARKET_TABLES
        with engine.connect() as c:
            assert c.execute(text("SELECT count(*) FROM sync_state")).scalar() == 1
        command.upgrade(cfg, "0003")
        with engine.connect() as c:
            assert c.execute(LEASE_ROWS).all() == [("market_sync", None, 0, None)]  # the token is lost: documented
    finally:
        engine.dispose()


@pytest.mark.parametrize("change", ["fencing_token = -1", "holder_id = 'half-held'",
                                    "expires_at = CURRENT_TIMESTAMP"])
def test_lease_constraints_refuse_impossible_rows(migrated_db, change):
    engine = create_engine(migrated_db)
    try:
        with pytest.raises(IntegrityError), engine.begin() as c:
            c.execute(text(f"UPDATE worker_lease SET {change}"))  # noqa: S608  (fixed test strings)
    finally:
        engine.dispose()


def test_a_database_still_at_0002_is_refused(empty_db):
    command.upgrade(alembic_config(empty_db), "0002")
    s = Settings(_env_file=None, app_env="test", database_url=empty_db)
    with pytest.raises(RuntimeError, match=rf"revision 0002.*{head()}"), TestClient(create_app(s)):
        pass
    assert tables(empty_db) == BASELINE_TABLES | MARKET_TABLES


def test_sqlite_price_columns_are_text_not_numeric():
    """Guards the SQLite float trap: a NUMERIC-affinity column would turn '0.00000001' into a float on write."""
    url = "sqlite://"
    engine = create_engine(url)
    try:
        Base.metadata.create_all(engine)
        with engine.connect() as c:
            declared = {r[1]: r[2] for r in c.execute(text("PRAGMA table_info(candles)"))}
        assert {declared[k] for k in ("open", "high", "low", "close", "volume", "quote_volume")} == {"VARCHAR(40)"}
    finally:
        engine.dispose()


# --- revision 0008 (M5 paper exchange journal; SQLite only until CI runs PostgreSQL) ---
H64 = "a" * 64


def test_the_journal_tables_arrive_with_0008_after_0006_and_leave_with_its_downgrade(empty_db):
    cfg = alembic_config(empty_db)
    command.upgrade(cfg, "0006")
    assert not (tables(empty_db) & JOURNAL_TABLES)
    command.upgrade(cfg, "0008")
    assert tables(empty_db) >= JOURNAL_TABLES
    command.downgrade(cfg, "0006")
    assert not (tables(empty_db) & JOURNAL_TABLES)


def test_the_journal_constraints_refuse_what_the_chain_forbids(empty_db):
    command.upgrade(alembic_config(empty_db), "head")
    engine = create_engine(empty_db)
    entry = ("INSERT INTO paper_journal_entries (seq, prev_hash, entry_hash, writer_epoch, unit_type, unit_key) "
             "VALUES (:s, :p, :h, 1, :t, :k)")
    ev = ("INSERT INTO paper_journal_evidence (seq, pos, stream, ident, fingerprint, record, order_id, ordinal) "
          "VALUES (:s, :pos, :st, :i, :f, '[]', :o, :n)")
    try:
        with engine.begin() as c:
            c.execute(text(entry), dict(s=1, p=H64, h="b" * 64, t="operator", k="genesis"))
            c.execute(text(ev), dict(s=1, pos=0, st="order_event", i="e1", f=H64, o="o1", n=0))

        def refused(sql, **params):
            with pytest.raises(IntegrityError), engine.begin() as c:
                c.execute(text(sql), params)
        refused(entry, s=2, p=H64, h="c" * 64, t="operator", k="genesis")  # same unit key
        refused(entry, s=2, p=H64, h="b" * 64, t="bar", k="k")  # same entry hash
        refused(entry, s=0, p=H64, h="d" * 64, t="bar", k="k")  # sequence must start at 1
        refused(entry, s=2, p="short", h="e" * 64, t="bar", k="k")  # hash shape
        refused(ev, s=1, pos=1, st="order_event", i="e1", f=H64, o=None, n=None)  # same evidence identity
        refused(ev, s=1, pos=1, st="order_event", i="e2", f=H64, o="o1", n=0)  # same order ordinal
        refused(ev, s=1, pos=1, st="order_event", i="e3", f=H64, o="o1", n=None)  # half an order pair
        refused(ev, s=1, pos=0, st="fill", i="f1", f=H64, o=None, n=None)  # same position in one unit
    finally:
        engine.dispose()


def test_downgrading_0008_is_refused_while_the_journal_holds_rows(empty_db):
    cfg = alembic_config(empty_db)
    command.upgrade(cfg, "head")
    engine = create_engine(empty_db)
    try:
        with engine.begin() as c:
            c.execute(text("INSERT INTO paper_journal_conflicts (code, unit_type, unit_key, writer_epoch) "
                           "VALUES ('STALE_WRITER', 'bar', 'k', 1)"))
        with pytest.raises(RuntimeError, match="would erase the journal"):
            command.downgrade(cfg, "0006")
        assert tables(empty_db) >= JOURNAL_TABLES
    finally:
        engine.dispose()


def test_the_journal_is_append_only_and_the_head_only_moves_forward(empty_db):
    command.upgrade(alembic_config(empty_db), "head")
    engine = create_engine(empty_db)
    try:
        with engine.begin() as c:
            c.execute(text("INSERT INTO paper_journal_head (journal_id, genesis_hash, head_seq, head_hash, "
                           "writer_epoch) VALUES ('main', :h, 0, :h, 1)"), {"h": H64})
            c.execute(text("INSERT INTO paper_journal_entries (seq, prev_hash, entry_hash, writer_epoch, unit_type, "
                           "unit_key) VALUES (1, :h, :e, 1, 'operator', 'genesis')"), {"h": H64, "e": "b" * 64})
            c.execute(text("INSERT INTO paper_journal_evidence (seq, pos, stream, ident, fingerprint, record) "
                           "VALUES (1, 0, 'fill', 'f1', :h, '[]')"), {"h": H64})
            c.execute(text("INSERT INTO paper_journal_conflicts (code, unit_type, unit_key, writer_epoch) "
                           "VALUES ('STALE_WRITER', 'bar', 'k', 1)"))

        def refused(sql):
            with pytest.raises(DBAPIError, match="append-only|never deleted|forward"), engine.begin() as c:
                c.execute(text(sql))
        for table, change in (("paper_journal_entries", "unit_key = 'x'"), ("paper_journal_evidence", "ident = 'x'"),
                              ("paper_journal_conflicts", "code = 'x'")):
            refused(f"UPDATE {table} SET {change}")  # noqa: S608 - fixed test strings
            refused(f"DELETE FROM {table}")  # noqa: S608
        refused("DELETE FROM paper_journal_head")
        refused("UPDATE paper_journal_head SET genesis_hash = '" + "c" * 64 + "'")
        refused("UPDATE paper_journal_head SET journal_id = 'other'")
        with engine.begin() as c:
            c.execute(text("UPDATE paper_journal_head SET head_seq = 1, writer_epoch = 2"))  # forward is allowed
        refused("UPDATE paper_journal_head SET head_seq = 0")
        refused("UPDATE paper_journal_head SET writer_epoch = 1")
    finally:
        engine.dispose()
