# ruff: noqa: S608  (test SQL is built only from constants in this file)
"""M2-C8d-1: migration 0007 and the network-authorization schema. Offline: disposable SQLite files only.

STORAGE ONLY: nothing here grants a permission or touches a network. The PostgreSQL half (`TestPostgres`) is skipped
locally without TEST_POSTGRES_URL and runs in CI: the PostgreSQL trigger and CHECK SQL is also rendered offline and
inspected, but it is NOT executed on a developer machine, so every PostgreSQL-only rule is UNVERIFIED until CI.
"""
import argparse
import hashlib
import importlib.util
import io
import re
import shutil
from pathlib import Path

import pytest
from alembic import command
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, event, inspect, text
from sqlalchemy.exc import DBAPIError, IntegrityError

from tradeplat.db import NETWORK_CAPABILITIES, Base, alembic_config
from tradeplat.market_data import network_capabilities as nc

ROOT = Path(__file__).resolve().parents[1]
NEW = ["network_deployment", "network_policy_snapshot", "network_authorization", "network_authorization_event"]
NEW_PROVIDERS = {"coingecko_rest_metadata", "binance_ws_notify"}
DEP = "123e4567-e89b-42d3-a456-426614174000"
DEP2 = "123e4567-e89b-42d3-a456-426614174001"
T0 = "2030-01-01 00:00:00"
T1 = "2030-01-01 00:30:00"  # T0 plus 1800 seconds


def make_policy(cap: nc.Capability = nc.Capability.BINANCE_REST_PUBLIC, **over: object) -> nc.CapabilityPolicy:
    base: dict[str, object] = dict(
        schema_version=1, capability=cap, provider=nc.PROVIDER_OF[cap], protocol=nc.PROTOCOL_OF[cap],
        hosts=("a.example.test",), endpoints=("/v1/one",), budget_per_min=10, request_timeout_ms=2000,
        connect_timeout_ms=1000, max_body_bytes=5000, max_lifetime_s=3600)
    base.update(over)
    return nc.CapabilityPolicy(**base)  # type: ignore[arg-type]


def snapshot_row(cap: nc.Capability = nc.Capability.BINANCE_REST_PUBLIC, **over: object) -> dict[str, object]:
    p = make_policy(cap)
    row: dict[str, object] = {"policy_hash": nc.policy_hash(p), "capability": cap.value,
                              "canonical_policy": nc.policy_to_canonical(p), "max_lifetime_s": 3600,
                              "created_at": T0}
    row.update(over)
    return row


def deployment_row(**over: object) -> dict[str, object]:
    row: dict[str, object] = {"generation": 1, "deployment_id": DEP, "provisioned_by": "operator-a",
                              "reason": "first provisioning", "created_at": T0}
    row.update(over)
    return row


def auth_row(epoch: int = 1, **over: object) -> dict[str, object]:
    row: dict[str, object] = {
        "capability": "binance_rest_public", "epoch": epoch, "policy_hash": nc.policy_hash(make_policy()),
        "deployment_id": DEP, "not_before": T0, "expires_at": T1, "lifetime_s": 1800, "operator": "operator-a",
        "reason": "research window", "created_at": T0}
    row.update(over)
    return row


def event_row(epoch: int = 1, **over: object) -> dict[str, object]:
    row: dict[str, object] = {"capability": "binance_rest_public", "epoch": epoch, "action": "REVOKE",
                              "operator": "operator-a", "reason": "stop", "created_at": T0}
    row.update(over)
    return row


# ---------- fixtures and helpers ----------

@pytest.fixture(scope="module")
def template(tmp_path_factory):
    path = tmp_path_factory.mktemp("net") / "template.db"
    command.upgrade(alembic_config(f"sqlite:///{path}"), "head")
    return path


def make_engine(path):
    engine = create_engine(f"sqlite:///{path}")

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


def seed(engine):
    with engine.begin() as c:
        insert(c, "network_deployment", deployment_row())
        insert(c, "network_policy_snapshot", snapshot_row())
        insert(c, "network_authorization", auth_row(1))
        insert(c, "network_authorization_event", event_row(1))


@pytest.fixture
def seeded(db):
    seed(db)
    return db


def count(engine, table):
    with engine.connect() as c:
        return c.execute(text(f"SELECT COUNT(*) FROM {table}")).scalar_one()


# ---------- migration chain, tables and models ----------

def test_0007_follows_0006_and_is_joined_by_0009():
    scripts = ScriptDirectory.from_config(alembic_config())
    assert scripts.get_revision("0007").down_revision == "0006"
    assert scripts.get_heads() == ["0009"]
    assert set(scripts.get_revision("0009").down_revision) == {"0007", "0008"}


def test_tables_and_columns_match_the_models(db):
    insp = inspect(db)
    assert set(NEW) <= set(insp.get_table_names())
    for table in NEW:
        model = Base.metadata.tables[table]
        assert [c["name"] for c in insp.get_columns(table)] == [c.name for c in model.columns], table
        nullable = {c["name"]: c["nullable"] for c in insp.get_columns(table)}
        assert nullable == {c.name: c.nullable for c in model.columns}, table


def test_every_column_is_required(db):
    for table in NEW:
        assert all(not c["nullable"] for c in inspect(db).get_columns(table)), table


def test_check_constraints_in_the_database_equal_the_models(db):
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
    assert insp.get_pk_constraint("network_deployment")["constrained_columns"] == ["generation"]
    assert insp.get_pk_constraint("network_policy_snapshot")["constrained_columns"] == ["policy_hash"]
    assert insp.get_pk_constraint("network_authorization")["constrained_columns"] == ["capability", "epoch"]
    assert insp.get_pk_constraint("network_authorization_event")["constrained_columns"] == ["id"]
    assert {u["name"] for u in insp.get_unique_constraints("network_deployment")} == {
        "uq_network_deployment_deployment_id"}
    assert {u["name"] for u in insp.get_unique_constraints("network_authorization_event")} == {
        "uq_network_authorization_event_once"}
    fks = {(f["referred_table"], tuple(f["constrained_columns"]), tuple(f["referred_columns"]))
           for f in insp.get_foreign_keys("network_authorization")}
    assert fks == {("network_policy_snapshot", ("policy_hash",), ("policy_hash",)),
                   ("network_deployment", ("deployment_id",), ("deployment_id",))}
    fks = {(f["referred_table"], tuple(f["constrained_columns"])) for f in
           insp.get_foreign_keys("network_authorization_event")}
    assert fks == {("network_authorization", ("capability", "epoch"))}


def test_capability_ids_agree_with_the_pure_contract_and_the_migration():
    assert set(NETWORK_CAPABILITIES) == {c.value for c in nc.Capability}
    spec = importlib.util.spec_from_file_location("m0007", ROOT / "migrations/versions/0007_network_authorization.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert set(re.findall(r"'([a-z_]+)'", module.CAPABILITIES)) == {c.value for c in nc.Capability}
    assert all(len(c) <= 32 for c in NETWORK_CAPABILITIES)


# ---------- the migration grants nothing ----------

def test_upgrade_creates_no_identity_snapshot_authorization_or_event(db):
    for table in NEW:
        assert count(db, table) == 0, table


def test_provider_state_gets_exactly_two_clear_rows_and_binance_spot_is_untouched(tmp_path):
    url = f"sqlite:///{tmp_path / 'p.db'}"
    cfg = alembic_config(url)
    command.upgrade(cfg, "0006")
    engine = create_engine(url)
    query = text("SELECT * FROM provider_state ORDER BY provider")
    with engine.connect() as c:
        before = [tuple(r) for r in c.execute(query)]
    assert [r[0] for r in before] == ["binance_spot"]
    command.upgrade(cfg, "head")
    with engine.connect() as c:
        after = [tuple(r) for r in c.execute(query)]
        cols = list(c.execute(query).keys())
    engine.dispose()
    assert [r[0] for r in after] == ["binance_spot", "binance_ws_notify", "coingecko_rest_metadata"]
    assert before[0] == next(r for r in after if r[0] == "binance_spot")  # byte-for-byte, timestamp included
    defaults = {"manual_block": 0, "ban_until": None, "cooldown_until": None, "strikes": 0,
                "last_restriction_kind": None, "last_http_status": None, "last_restriction_at": None,
                "requested_wait_s": None, "in_flight_holder": None, "in_flight_epoch": 0, "in_flight_until": None}
    for row in after[1:]:
        assert {k: v for k, v in zip(cols, row, strict=True) if k not in ("provider", "updated_at")} == defaults
    assert NEW_PROVIDERS == {r[0] for r in after[1:]}


def test_the_provider_state_table_definition_is_unchanged(tmp_path):
    url = f"sqlite:///{tmp_path / 'd.db'}"
    command.upgrade(alembic_config(url), "0006")
    engine = create_engine(url)

    def definition():
        insp = inspect(engine)
        return ([(c["name"], str(c["type"]), c["nullable"]) for c in insp.get_columns("provider_state")],
                sorted(c["name"] for c in insp.get_check_constraints("provider_state")),
                insp.get_pk_constraint("provider_state"), sorted(i["name"] for i in insp.get_indexes("provider_state")))

    before = definition()
    command.upgrade(alembic_config(url), "head")
    assert definition() == before
    engine.dispose()


# ---------- valid history and constraints ----------

def test_a_full_valid_history_is_accepted(seeded):
    with seeded.begin() as c:
        insert(c, "network_authorization", auth_row(2))
        insert(c, "network_authorization", auth_row(7))  # gaps are allowed: epochs need only increase
        insert(c, "network_deployment", deployment_row(generation=2, deployment_id=DEP2, reason="rotated"))
        insert(c, "network_policy_snapshot", snapshot_row(nc.Capability.BINANCE_WS_NOTIFY))
    assert count(seeded, "network_authorization") == 3


DEPLOYMENT_BAD = [
    {"generation": 0}, {"generation": -1}, {"deployment_id": DEP.upper()}, {"deployment_id": DEP[:-1]},
    {"deployment_id": DEP + "0"}, {"provisioned_by": "  "}, {"provisioned_by": ""}, {"reason": " "}, {"reason": ""},
    {"provisioned_by": None}, {"reason": None}, {"created_at": None}, {"deployment_id": None},
]  # (SQLite numbers a NULL generation itself; PostgreSQL refuses it: see TestPostgres)
SNAPSHOT_BAD = [
    {"policy_hash": "a" * 63}, {"policy_hash": "A" * 64}, {"capability": "binance_spot"}, {"capability": "BINANCE"},
    {"canonical_policy": b""}, {"canonical_policy": b"x" * 4097}, {"max_lifetime_s": 0}, {"max_lifetime_s": -5},
    {"canonical_policy": None}, {"max_lifetime_s": None}, {"capability": None}, {"created_at": None},
]
AUTH_BAD = [
    {"capability": "binance_spot"}, {"epoch": 0}, {"epoch": -3}, {"lifetime_s": 0}, {"expires_at": T0},
    {"expires_at": "2029-12-31 00:00:00"}, {"operator": " "}, {"reason": ""}, {"policy_hash": "f" * 64},
    {"deployment_id": DEP2}, {"operator": None}, {"reason": None}, {"not_before": None}, {"expires_at": None},
    {"lifetime_s": None}, {"created_at": None},
]
EVENT_BAD = [
    {"action": "ACTIVATE"}, {"action": "revoke"}, {"operator": "  "}, {"reason": ""}, {"epoch": 9},
    {"capability": "coingecko_rest_metadata"}, {"operator": None}, {"reason": None}, {"created_at": None},
    {"action": None},
]


@pytest.mark.parametrize("over", DEPLOYMENT_BAD, ids=[str(i) for i in range(len(DEPLOYMENT_BAD))])
def test_deployment_constraints(db, over):
    with pytest.raises(IntegrityError), db.begin() as c:
        insert(c, "network_deployment", deployment_row(**over))


@pytest.mark.parametrize("over", SNAPSHOT_BAD, ids=[str(i) for i in range(len(SNAPSHOT_BAD))])
def test_snapshot_constraints(db, over):
    with pytest.raises(IntegrityError), db.begin() as c:
        insert(c, "network_policy_snapshot", snapshot_row(**over))


@pytest.mark.parametrize("over", AUTH_BAD, ids=[str(i) for i in range(len(AUTH_BAD))])
def test_authorization_constraints(seeded, over):
    with pytest.raises(IntegrityError), seeded.begin() as c:
        insert(c, "network_authorization", auth_row(**{"epoch": 2, **over}))
    assert count(seeded, "network_authorization") == 1


@pytest.mark.parametrize("over", EVENT_BAD, ids=[str(i) for i in range(len(EVENT_BAD))])
def test_event_constraints(seeded, over):
    with pytest.raises(IntegrityError), seeded.begin() as c:
        insert(c, "network_authorization_event", event_row(**{"epoch": 1, **over}))
    assert count(seeded, "network_authorization_event") == 1


def test_a_duplicate_identity_generation_or_epoch_or_revocation_is_refused(seeded):
    for table, row in (("network_deployment", deployment_row()),
                       ("network_deployment", deployment_row(generation=2)),  # same deployment_id again
                       ("network_policy_snapshot", snapshot_row()),
                       ("network_authorization", auth_row(1)),
                       ("network_authorization_event", event_row(1))):
        with pytest.raises(IntegrityError), seeded.begin() as c:
            insert(c, table, row)


def test_the_two_hashes_must_be_real_snapshot_and_deployment_rows(seeded):
    with pytest.raises(IntegrityError), seeded.begin() as c:
        insert(c, "network_authorization", auth_row(2, policy_hash="e" * 64))
    with pytest.raises(IntegrityError), seeded.begin() as c:
        insert(c, "network_authorization", auth_row(2, deployment_id=DEP2))


def test_the_exact_policy_bytes_are_stored_and_read_back(seeded):
    with seeded.connect() as c:
        stored = c.execute(text("SELECT canonical_policy FROM network_policy_snapshot")).scalar_one()
    assert bytes(stored) == nc.policy_to_canonical(make_policy())
    assert hashlib.sha256(bytes(stored)).hexdigest() == nc.policy_hash(make_policy())
    assert nc.policy_from_canonical(bytes(stored)) == make_policy()


def test_the_largest_allowed_policy_is_stored_exactly(db):
    blob = bytes(range(256)) * 16  # exactly 4096 bytes
    with db.begin() as c:
        insert(c, "network_policy_snapshot", snapshot_row(canonical_policy=blob, policy_hash="b" * 64))
    with db.connect() as c:
        assert bytes(c.execute(text("SELECT canonical_policy FROM network_policy_snapshot")).scalar_one()) == blob


# ---------- append-only ----------

@pytest.mark.parametrize(("table", "column", "value"), [
    ("network_deployment", "reason", "'x'"), ("network_policy_snapshot", "max_lifetime_s", "1"),
    ("network_authorization", "reason", "'x'"), ("network_authorization", "lifetime_s", "1"),
    ("network_authorization_event", "reason", "'x'"), ("network_authorization_event", "action", "'REVOKE'"),
])
def test_update_is_refused_even_when_nothing_changes(seeded, table, column, value):
    with pytest.raises(DBAPIError, match="append-only"):
        run(seeded, f"UPDATE {table} SET {column} = {value}")


@pytest.mark.parametrize("table", NEW)
def test_delete_is_refused(seeded, table):
    with pytest.raises(DBAPIError, match="append-only"):
        run(seeded, f"DELETE FROM {table}")
    assert count(seeded, table) == 1


def test_a_revocation_can_never_be_undone_or_replaced(seeded):
    with pytest.raises(DBAPIError, match="append-only"):
        run(seeded, "DELETE FROM network_authorization_event")
    with pytest.raises(IntegrityError), seeded.begin() as c:
        insert(c, "network_authorization_event", event_row(1, reason="again"))  # duplicates are refused, not stacked


def test_revoking_an_older_epoch_is_allowed_and_a_missing_epoch_is_not(seeded):
    with seeded.begin() as c:
        insert(c, "network_authorization", auth_row(2))
        insert(c, "network_authorization_event", event_row(2))
    with pytest.raises(IntegrityError), seeded.begin() as c:
        insert(c, "network_authorization_event", event_row(5))


# ---------- the insert guard (SQLite parity subset) ----------

def test_the_guard_refuses_a_missing_snapshot_a_foreign_capability_and_too_long_a_life(seeded):
    cases = [auth_row(2, policy_hash="d" * 64),
             auth_row(2, capability="coingecko_rest_metadata"),  # snapshot belongs to binance_rest_public
             auth_row(2, lifetime_s=3601, expires_at="2030-01-01 01:00:01")]
    for row in cases:
        with pytest.raises(DBAPIError, match="insert refused"), seeded.begin() as c:
            insert(c, "network_authorization", row)
    assert count(seeded, "network_authorization") == 1


def test_the_guard_accepts_the_maximum_lifetime_and_refuses_one_second_more(seeded):
    with seeded.begin() as c:
        insert(c, "network_authorization", auth_row(2, lifetime_s=3600, expires_at="2030-01-01 01:00:00"))
    with pytest.raises(DBAPIError, match="insert refused"), seeded.begin() as c:
        insert(c, "network_authorization", auth_row(3, lifetime_s=3601, expires_at="2030-01-01 01:00:01"))


@pytest.mark.parametrize("epoch", [1, 2])
def test_the_guard_refuses_an_equal_or_lower_epoch(seeded, epoch):
    with seeded.begin() as c:
        insert(c, "network_authorization", auth_row(2))
    with pytest.raises(DBAPIError, match="insert refused|UNIQUE|constraint"), seeded.begin() as c:
        insert(c, "network_authorization", auth_row(epoch, reason="again"))
    assert count(seeded, "network_authorization") == 2


def test_epochs_are_tracked_per_capability(seeded):
    with seeded.begin() as c:
        insert(c, "network_policy_snapshot", snapshot_row(nc.Capability.BINANCE_WS_NOTIFY))
        insert(c, "network_authorization", auth_row(
            1, capability="binance_ws_notify",
            policy_hash=nc.policy_hash(make_policy(nc.Capability.BINANCE_WS_NOTIFY))))
    assert count(seeded, "network_authorization") == 2  # epoch 1 again, for another capability


# ---------- downgrade safety ----------

def migrated(tmp_path, name="d.db"):
    url = f"sqlite:///{tmp_path / name}"
    command.upgrade(alembic_config(url), "head")
    return url


def with_flag(url, value="yes"):
    cfg = alembic_config(url)
    cfg.cmd_opts = argparse.Namespace(x=[f"confirm_erase_network_authorization={value}"])
    return cfg


def populate(url):
    engine = create_engine(url)
    seed(engine)
    engine.dispose()


def names(url):
    engine = create_engine(url)
    try:
        return set(inspect(engine).get_table_names())
    finally:
        engine.dispose()


def providers(url):
    engine = create_engine(url)
    try:
        with engine.connect() as c:
            return [r[0] for r in c.execute(text("SELECT provider FROM provider_state ORDER BY provider"))]
    finally:
        engine.dispose()


def test_downgrade_of_an_empty_schema_needs_no_confirmation_and_removes_only_its_own_rows(tmp_path):
    url = migrated(tmp_path)
    command.downgrade(alembic_config(url), "0006")
    assert not set(NEW) & names(url) and "signals" in names(url)
    assert providers(url) == ["binance_spot"]
    command.upgrade(alembic_config(url), "head")  # and it comes back
    assert providers(url) == ["binance_spot", "binance_ws_notify", "coingecko_rest_metadata"]


def test_downgrade_with_history_is_refused_and_changes_nothing(tmp_path):
    url = migrated(tmp_path)
    populate(url)
    with pytest.raises(RuntimeError, match="refusing to downgrade 0007"):
        command.downgrade(alembic_config(url), "0006")
    assert set(NEW) <= names(url)
    engine = create_engine(url)
    with engine.connect() as c:
        # SQLite has no transactional DDL: the no-op merge step (and an empty journal) may already be undone
        assert "0007" in c.execute(text("SELECT version_num FROM alembic_version")).scalars().all()
    engine.dispose()
    assert count(create_engine(url), "network_authorization") == 1


@pytest.mark.parametrize("value", ["true", "YES", "1", ""])
def test_the_wrong_confirmation_value_does_not_count(tmp_path, value):
    url = migrated(tmp_path)
    populate(url)
    with pytest.raises(RuntimeError, match="refusing"):
        command.downgrade(with_flag(url, value), "0006")


def test_a_confirmed_downgrade_erases_only_the_network_tables(tmp_path):
    url = migrated(tmp_path)
    populate(url)
    engine = create_engine(url)
    run(engine, "UPDATE provider_state SET strikes = 4, manual_block = 1 WHERE provider = 'binance_spot'")
    engine.dispose()
    command.downgrade(with_flag(url), "0006")
    assert not set(NEW) & names(url) and {"provider_state", "provider_state_audit", "signals"} <= names(url)
    assert providers(url) == ["binance_spot"]
    engine = create_engine(url)
    with engine.connect() as c:
        assert c.execute(text("SELECT strikes, manual_block FROM provider_state")).one() == (4, 1)  # never touched
    engine.dispose()


@pytest.mark.parametrize("change", ["strikes = 1", "manual_block = 1", "in_flight_epoch = 3",
                                    "ban_until = CURRENT_TIMESTAMP", "cooldown_until = CURRENT_TIMESTAMP",
                                    "requested_wait_s = 9",
                                    "in_flight_holder = 'h', in_flight_until = CURRENT_TIMESTAMP",
                                    "last_restriction_kind = 'RATE_LIMIT', last_http_status = 429, "
                                    "last_restriction_at = CURRENT_TIMESTAMP"])
@pytest.mark.parametrize("flag", [None, "yes"])
def test_a_restriction_on_an_added_provider_row_blocks_the_downgrade_even_when_confirmed(tmp_path, change, flag):
    url = migrated(tmp_path)
    populate(url)
    engine = create_engine(url)
    run(engine, f"UPDATE provider_state SET {change} WHERE provider = 'coingecko_rest_metadata'")
    with engine.connect() as c:
        before = {t: c.execute(text(f"SELECT count(*) FROM {t}")).scalar_one() for t in NEW}
        rows_before = [tuple(r) for r in c.execute(text("SELECT * FROM provider_state ORDER BY provider"))]
    cfg = alembic_config(url) if flag is None else with_flag(url, flag)
    with pytest.raises(RuntimeError, match="holds a restriction"):
        command.downgrade(cfg, "0006")
    with engine.connect() as c:  # a refusal changes nothing: every history row and every provider row is as it was
        assert {t: c.execute(text(f"SELECT count(*) FROM {t}")).scalar_one() for t in NEW} == before == {
            t: 1 for t in NEW}
        assert [tuple(r) for r in c.execute(text("SELECT * FROM provider_state ORDER BY provider"))] == rows_before
    engine.dispose()
    assert set(NEW) <= names(url)


def test_offline_downgrade_always_needs_the_flag_and_only_deletes_pristine_provider_rows(tmp_path):
    url = f"sqlite:///{tmp_path / 'o.db'}"
    cfg = alembic_config(url)
    cfg.output_buffer = io.StringIO()
    with pytest.raises(RuntimeError, match="offline downgrade of 0007"):
        command.downgrade(cfg, "0007:0006", sql=True)
    cfg = with_flag(url)
    cfg.output_buffer = io.StringIO()
    command.downgrade(cfg, "0007:0006", sql=True)
    sql = cfg.output_buffer.getvalue()
    assert "DROP TABLE network_authorization_event" in sql and "DELETE FROM provider_state" in sql
    assert "binance_spot" not in sql.split("DELETE FROM provider_state")[1].split(";")[0].replace(
        "'coingecko_rest_metadata', 'binance_ws_notify'", "")  # binance_spot is never named in the delete
    assert "strikes = 0" in sql and "in_flight_epoch = 0" in sql  # only untouched rows


# ---------- offline PostgreSQL rendering and dialect refusal ----------

def render_postgres(spec: str, flag: bool = False) -> str:
    cfg = alembic_config("postgresql+psycopg://user:pw@localhost/none")  # never connected: offline SQL only
    if flag:
        cfg.cmd_opts = argparse.Namespace(x=["confirm_erase_network_authorization=yes"])
    cfg.output_buffer = io.StringIO()
    (command.downgrade if flag else command.upgrade)(cfg, spec, sql=True)
    return cfg.output_buffer.getvalue()


def test_postgres_ddl_is_rendered_with_every_protection():
    sql = render_postgres("0006:0007")
    for table in NEW:
        assert f"CREATE TRIGGER trg_{table}_no_change BEFORE UPDATE OR DELETE ON {table}" in sql
        assert f"CREATE TRIGGER trg_{table}_no_truncate BEFORE TRUNCATE ON {table}" in sql
    assert "CREATE TRIGGER trg_network_authorization_guard BEFORE INSERT ON network_authorization" in sql
    assert sql.count("CREATE FUNCTION") == 2 and "LANGUAGE plpgsql" in sql
    assert "interval '1 second'" in sql and "NEW.epoch <= current_max" in sql and "NOT FOUND" in sql
    assert "policy_hash = encode(sha256(canonical_policy), 'hex')" in sql  # built in since PostgreSQL 11: no extension
    assert "CREATE EXTENSION" not in sql.upper()
    assert "'^[0-9a-f]{64}$'" in sql and "[0-9a-f]{8}-[0-9a-f]{4}" in sql
    for line in (ln for ln in sql.splitlines() if ln.startswith("CREATE FUNCTION")):
        assert ":" not in line and "%" not in line  # SQLAlchemy and psycopg would read these as parameters
    assert sql.count("CREATE TABLE") == 4 and "DROP" not in sql
    assert "BIGSERIAL" in sql or "BIGINT GENERATED" in sql
    assert sql.count("INSERT INTO provider_state") == 2
    assert "INSERT INTO network_" not in sql  # no identity, snapshot, authorization or event is ever created


def test_postgres_downgrade_renders_function_removal_and_a_guarded_delete():
    sql = render_postgres("0007:0006", flag=True)
    assert "DROP FUNCTION IF EXISTS network_authorization_guard()" in sql
    assert "DROP FUNCTION IF EXISTS network_authorization_reject()" in sql
    assert sql.count("DROP TABLE") == 4 and "binance_spot" not in sql


def test_an_unsupported_dialect_gets_no_tables_without_triggers():
    spec = importlib.util.spec_from_file_location("m0007", ROOT / "migrations/versions/0007_network_authorization.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    with pytest.raises(RuntimeError, match="no trigger definitions"):
        module._create_triggers("mysql")


# ---------- security: the schema is storage only ----------

def test_only_the_models_file_mentions_the_new_tables_among_production_modules():
    needles = ("network_authorization", "network_deployment", "network_policy_snapshot", "NetworkAuthorizationRow",
               "NetworkDeploymentRow", "NetworkPolicySnapshotRow", "NetworkAuthorizationEventRow")
    allowed = {  # production module -> the table names it may use (C8e-3b policy, C8e-3c deployment repository)
        "network_cli.py": ("network_authorization", "network_deployment"),  # D-038: module imports only, no rows
        "network_policy_repository.py": ("network_policy_snapshot", "NetworkPolicySnapshotRow"),
        "network_deployment_repository.py": ("network_deployment", "NetworkDeploymentRow"),
        "network_authorization_repository.py": (  # C8e-4c activation writer: reads the facts, inserts one epoch
            "network_authorization", "network_deployment", "network_policy_snapshot", "NetworkAuthorizationRow",
            "NetworkAuthorizationEventRow", "NetworkDeploymentRow", "NetworkPolicySnapshotRow"),
        "network_request_gate.py": (  # C8e-5c-B check path: reads the highest rows, writes none of these tables
            "NetworkAuthorizationRow", "NetworkAuthorizationEventRow", "NetworkDeploymentRow",
            "NetworkPolicySnapshotRow"),
    }
    users = []
    for p in (ROOT / "tradeplat").rglob("*.py"):
        if p.name == "db.py":
            continue
        text = p.read_text(encoding="utf-8").replace("network_authorization_contract", "")  # the pure module's name
        if any(n in text for n in needles if n not in allowed.get(p.name, ())):
            users.append(p.name)
    assert users == []


def test_the_migration_has_no_network_credential_or_default_identity_code():
    source = (ROOT / "migrations/versions/0007_network_authorization.py").read_text(encoding="utf-8")
    for forbidden in ("httpx", "socket", "urllib", "requests", "os.environ", "import uuid", "uuid4", "secrets",
                      "random", "api_key", "apikey", "password", "token"):
        assert forbidden not in source.lower().replace("fencing", ""), forbidden
    assert "INSERT INTO network_" not in source and "network_deployment" in source
    assert not re.search(r"insert\(\s*(sa\.)?table\(\s*[\"']network_", source)


def test_no_authorization_or_gate_code_was_added():
    prod = {p.name for p in (ROOT / "tradeplat" / "market_data").rglob("*.py")}
    # the authorization-named modules are the pure contract (C8e-2) and the repository (C8e-4c); the ONLY gate module is
    # the capability request gate (C8e-5c-B, check path only; the legacy provider_gate.py predates this milestone).
    # Any other gate or factory module is refused by name, whatever it is called, as long as it says gate or factory.
    allowed = ("network_authorization_contract.py", "network_authorization_repository.py", "network_factory.py",
               "network_request_gate.py", "provider_gate.py")  # network_factory.py: C8f-B-B, disabled and pure
    assert not {n for n in prod if "gate" in n or "factory" in n or "authorization" in n if n not in allowed}


# ---------- PostgreSQL (CI only) ----------

@pytest.fixture
def net_pg(postgres_db):
    """The disposable PostgreSQL database from the shared fixture (it is validated against the throwaway-database guard
    there). These tests leave authorization rows, which no one may delete (append-only), so teardown removes the schema
    the way an operator must: the real downgrade with the explicit confirmation flag. Teardown is a fixture, not a
    finally block, so a failing assertion and a failing cleanup are reported separately and neither hides the other.
    It does NOT clear restrictions: a test that sets one must reset it itself, or this downgrade refuses, loudly."""
    yield postgres_db
    command.downgrade(with_flag(postgres_db), "0006")


class TestPostgres:
    """Runs against the PostgreSQL 16 service in CI. Skipped locally without TEST_POSTGRES_URL. Until CI has run them
    the PostgreSQL-only rules are UNVERIFIED."""

    def test_append_only_and_truncate(self, net_pg):
        engine = create_engine(net_pg)
        try:
            seed(engine)
            for table in NEW:
                with pytest.raises(DBAPIError, match="append-only"):
                    run(engine, f"UPDATE {table} SET created_at = created_at")
                with pytest.raises(DBAPIError, match="append-only"):
                    run(engine, f"DELETE FROM {table}")
                with pytest.raises(DBAPIError, match="append-only"):
                    run(engine, f"TRUNCATE {table} CASCADE")
        finally:
            engine.dispose()

    def test_snapshot_hash_must_be_lowercase_hex_and_the_sha256_of_the_bytes(self, net_pg):
        engine = create_engine(net_pg)
        try:
            good = snapshot_row()
            with engine.begin() as c:
                insert(c, "network_policy_snapshot", good)
            wrong_bytes = hashlib.sha256(b"other").hexdigest()
            for over in ({"policy_hash": wrong_bytes}, {"policy_hash": "g" * 64}, {"policy_hash": "A" * 64}):
                with pytest.raises(IntegrityError), engine.begin() as c:
                    insert(c, "network_policy_snapshot", snapshot_row(**over))
        finally:
            engine.dispose()

    def test_deployment_id_must_be_a_canonical_uuid(self, net_pg):
        engine = create_engine(net_pg)
        try:
            for bad in ("z" * 36, "123e4567e89b-42d3-a456-4266141740001", "123e4567-e89b-42d3-a456-42661417400g"):
                with pytest.raises(IntegrityError), engine.begin() as c:
                    insert(c, "network_deployment", deployment_row(deployment_id=bad))
            with pytest.raises(IntegrityError), engine.begin() as c:
                insert(c, "network_deployment", deployment_row(generation=None))  # no silent numbering on PostgreSQL
            with engine.begin() as c:
                insert(c, "network_deployment", deployment_row())
        finally:
            engine.dispose()

    def test_authorization_guard_enforces_snapshot_lifetime_exact_expiry_and_epoch(self, net_pg):
        engine = create_engine(net_pg)
        try:
            seed(engine)
            bad = [
                (auth_row(2, policy_hash=hashlib.sha256(b"none").hexdigest()), "snapshot missing"),
                (auth_row(2, capability="coingecko_rest_metadata"), "snapshot missing|another capability"),
                (auth_row(2, lifetime_s=3601, expires_at="2030-01-01 01:00:01"), "lifetime above"),
                (auth_row(2, expires_at="2030-01-01 00:30:01"), "expires_at is not"),  # one second off
                (auth_row(2, expires_at="2030-01-01 00:29:59"), "expires_at is not"),
                (auth_row(1, reason="again"), "duplicate key|epoch must exceed"),
            ]
            for row, message in bad:
                with pytest.raises(DBAPIError, match=message), engine.begin() as c:
                    insert(c, "network_authorization", row)
            with engine.begin() as c:
                insert(c, "network_authorization", auth_row(2))
                insert(c, "network_authorization", auth_row(9))
            with pytest.raises(DBAPIError, match="epoch must exceed"), engine.begin() as c:
                insert(c, "network_authorization", auth_row(5))  # lower than the current maximum 9
            assert count(engine, "network_authorization") == 3
        finally:
            engine.dispose()

    def test_downgrade_guards_hold_on_postgresql_and_a_refusal_changes_nothing(self, net_pg):
        engine = create_engine(net_pg)

        def state():
            with engine.connect() as c:
                tables = {t: c.execute(text(f"SELECT count(*) FROM {t}")).scalar_one() for t in NEW}
                rows = [tuple(r) for r in c.execute(text(
                    "SELECT provider, strikes, manual_block FROM provider_state ORDER BY provider"))]
            return tables, rows

        try:
            seed(engine)
            before = state()
            with pytest.raises(RuntimeError, match="refusing to downgrade 0007"):
                command.downgrade(alembic_config(net_pg), "0006")
            assert state() == before
            run(engine, "UPDATE provider_state SET strikes = 2 WHERE provider = 'binance_ws_notify'")
            before = state()
            for cfg in (alembic_config(net_pg), with_flag(net_pg)):
                with pytest.raises(RuntimeError, match="holds a restriction"):
                    command.downgrade(cfg, "0006")
                assert state() == before  # all four tables and all three provider rows exactly as they were
        finally:
            run(engine, "UPDATE provider_state SET strikes = 0 WHERE provider = 'binance_ws_notify'")
            engine.dispose()

    def test_existing_binance_spot_state_survives_the_round_trip(self, net_pg):
        engine = create_engine(net_pg)
        try:
            run(engine, "UPDATE provider_state SET strikes = 3, manual_block = TRUE WHERE provider = 'binance_spot'")
            command.downgrade(alembic_config(net_pg), "0006")  # empty tables, pristine rows: allowed
            command.upgrade(alembic_config(net_pg), "head")
            with engine.connect() as c:
                assert c.execute(text("SELECT strikes, manual_block FROM provider_state "
                                      "WHERE provider = 'binance_spot'")).one() == (3, True)
                assert c.execute(text("SELECT count(*) FROM provider_state")).scalar_one() == 3
        finally:
            run(engine, "UPDATE provider_state SET strikes = 0, manual_block = FALSE WHERE provider = 'binance_spot'")
            engine.dispose()
