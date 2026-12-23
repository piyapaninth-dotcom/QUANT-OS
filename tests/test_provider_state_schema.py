"""Migration 0004: the provider_state table (D-020, S5). Schema only: no application code uses the table yet.

Runs on throwaway databases made by the `empty_db` fixture (temporary SQLite files; PostgreSQL only where CI provides
TEST_POSTGRES_URL). Never touches the configured database.
"""
import re
from pathlib import Path

import pytest
from alembic import command
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import IntegrityError

from tradeplat.db import alembic_config

ROOT = Path(__file__).resolve().parents[1]
COLUMNS = {"provider", "manual_block", "ban_until", "cooldown_until", "strikes", "last_restriction_kind",
           "last_http_status", "last_restriction_at", "requested_wait_s", "in_flight_holder", "in_flight_epoch",
           "in_flight_until", "updated_at"}
NOT_NULL = {"provider", "manual_block", "strikes", "in_flight_epoch", "updated_at"}
CHECKS = {f"ck_provider_state_{n}" for n in ("strikes_nonneg", "epoch_nonneg", "marker_complete",
                                              "last_restriction_valid", "requested_wait_positive")}
ROW = text("SELECT provider, manual_block, ban_until, cooldown_until, strikes, last_restriction_kind, "
           "last_http_status, last_restriction_at, requested_wait_s, in_flight_holder, in_flight_epoch, "
           "in_flight_until FROM provider_state")


@pytest.fixture
def engine(migrated_db):
    engine = create_engine(migrated_db)
    yield engine
    engine.dispose()


def refused(engine, sql):
    with pytest.raises(IntegrityError), engine.begin() as c:
        c.execute(text(sql))


def accepted(engine, sql):
    with engine.begin() as c:
        c.execute(text(sql))


# --- upgrade ---

def test_upgrade_creates_the_table_with_only_clear_rows(engine):
    # binance_spot from 0004; the two capability rows were added by 0007 (M2-C8d-1) in the same clear state.
    with engine.connect() as c:
        rows = sorted(tuple(r) for r in c.execute(ROW).all())
        stamps = c.execute(text("SELECT updated_at FROM provider_state")).scalars().all()
    clear = (False, None, None, 0, None, None, None, None, None, 0, None)
    assert rows == [(name, *clear) for name in ("binance_spot", "binance_ws_notify", "coingecko_rest_metadata")]
    assert len(stamps) == 3 and None not in stamps


def test_columns_nullability_primary_key_and_checks(engine):
    insp = inspect(engine)
    cols = {c["name"]: c for c in insp.get_columns("provider_state")}
    assert set(cols) == COLUMNS
    assert {n for n, c in cols.items() if not c["nullable"]} == NOT_NULL
    assert insp.get_pk_constraint("provider_state")["constrained_columns"] == ["provider"]
    assert {c["name"] for c in insp.get_check_constraints("provider_state")} == CHECKS


def test_defaults_apply_when_a_row_gives_only_its_name_and_time(engine):
    accepted(engine, "INSERT INTO provider_state (provider, updated_at) VALUES ('other', CURRENT_TIMESTAMP)")
    with engine.connect() as c:
        row = c.execute(text("SELECT manual_block, strikes, in_flight_epoch FROM provider_state "
                             "WHERE provider = 'other'")).one()
    assert tuple(row) == (False, 0, 0)


def test_the_provider_name_is_unique(engine):
    refused(engine, "INSERT INTO provider_state (provider, updated_at) VALUES ('binance_spot', CURRENT_TIMESTAMP)")


@pytest.mark.parametrize("sql", [
    "INSERT INTO provider_state (provider) VALUES ('no_time')",  # updated_at is required
    "UPDATE provider_state SET updated_at = NULL",
    "UPDATE provider_state SET manual_block = NULL",
    "UPDATE provider_state SET strikes = NULL",
    "UPDATE provider_state SET in_flight_epoch = NULL",
])
def test_required_columns_refuse_null(engine, sql):
    refused(engine, sql)


# --- restriction history ---

@pytest.mark.parametrize("kind,code", [("RATE_LIMIT", 429), ("BAN", 418), ("GEO", 451)])
def test_a_valid_kind_and_status_pair_is_accepted(engine, kind, code):
    accepted(engine, f"UPDATE provider_state SET last_restriction_kind = '{kind}', last_http_status = {code}, "  # noqa: S608
                     "last_restriction_at = CURRENT_TIMESTAMP")
    accepted(engine, "UPDATE provider_state SET last_restriction_kind = NULL, last_http_status = NULL, "
                     "last_restriction_at = NULL")  # and back to none


@pytest.mark.parametrize("kind,code", [("RATE_LIMIT", 418), ("RATE_LIMIT", 451), ("BAN", 429), ("BAN", 451),
                                       ("GEO", 429), ("GEO", 418), ("RATE_LIMIT", 200), ("RATE_LIMIT", 500),
                                       ("rate_limit", 429), ("TIMEOUT", 429), ("", 429), ("BAN", 0)])
def test_an_invalid_kind_and_status_pair_is_refused(engine, kind, code):
    refused(engine, f"UPDATE provider_state SET last_restriction_kind = '{kind}', last_http_status = {code}, "  # noqa: S608
                    "last_restriction_at = CURRENT_TIMESTAMP")


@pytest.mark.parametrize("change", [
    "last_restriction_kind = 'BAN'",  # a kind alone
    "last_http_status = 418",  # a status alone
    "last_restriction_at = CURRENT_TIMESTAMP",  # a time alone
    "last_restriction_kind = 'BAN', last_http_status = 418",  # no time
    "last_restriction_kind = 'BAN', last_restriction_at = CURRENT_TIMESTAMP",  # no status
    "last_http_status = 418, last_restriction_at = CURRENT_TIMESTAMP",  # no kind
])
def test_the_history_columns_are_all_set_or_all_empty(engine, change):
    refused(engine, f"UPDATE provider_state SET {change}")  # noqa: S608


# --- counters, marker, diagnostic ---

@pytest.mark.parametrize("change", ["strikes = -1", "in_flight_epoch = -1", "strikes = -2147483648"])
def test_negative_counters_are_refused(engine, change):
    refused(engine, f"UPDATE provider_state SET {change}")  # noqa: S608


def test_zero_and_large_counters_are_accepted(engine):
    accepted(engine, "UPDATE provider_state SET strikes = 2147483647, in_flight_epoch = 9223372036854775807")
    accepted(engine, "UPDATE provider_state SET strikes = 0, in_flight_epoch = 0")


@pytest.mark.parametrize("change", ["in_flight_holder = 'h1'", "in_flight_until = CURRENT_TIMESTAMP"])
def test_a_half_set_marker_is_refused(engine, change):
    refused(engine, f"UPDATE provider_state SET {change}")  # noqa: S608


def test_a_complete_marker_is_accepted_and_can_be_cleared(engine):
    accepted(engine, "UPDATE provider_state SET in_flight_holder = 'h1', in_flight_until = CURRENT_TIMESTAMP, "
                     "in_flight_epoch = 5")
    accepted(engine, "UPDATE provider_state SET in_flight_holder = NULL, in_flight_until = NULL")
    with engine.connect() as c:
        assert c.execute(text("SELECT in_flight_epoch FROM provider_state")).scalar() == 5  # the epoch is kept


@pytest.mark.parametrize("value", ["0", "-1", "-604801"])
def test_the_diagnostic_duration_must_be_positive(engine, value):
    refused(engine, f"UPDATE provider_state SET requested_wait_s = {value}")  # noqa: S608


@pytest.mark.parametrize("value", ["1", "604801", "999999999", "NULL"])
def test_a_positive_or_missing_diagnostic_duration_is_accepted(engine, value):
    accepted(engine, f"UPDATE provider_state SET requested_wait_s = {value}")  # noqa: S608


def test_restrictions_and_a_manual_block_can_be_stored_together(engine):
    accepted(engine, "UPDATE provider_state SET manual_block = TRUE, ban_until = CURRENT_TIMESTAMP, "
                     "cooldown_until = CURRENT_TIMESTAMP, strikes = 3")
    with engine.connect() as c:
        row = c.execute(text(ROW.text + " WHERE provider = 'binance_spot'")).one()
    assert row[1] in (True, 1) and row[4] == 3 and row[2] is not None and row[3] is not None


# --- downgrade ---

def test_downgrade_removes_only_this_table_and_erases_the_restrictions(empty_db):
    cfg = alembic_config(empty_db)
    command.upgrade(cfg, "0004")
    engine = create_engine(empty_db)
    try:
        accepted(engine, "UPDATE provider_state SET strikes = 4, in_flight_epoch = 9, manual_block = TRUE")
        command.downgrade(cfg, "0003")
        names = set(inspect(engine).get_table_names())
        assert "provider_state" not in names and "worker_lease" in names  # the lease is untouched
        with engine.connect() as c:
            assert c.execute(text("SELECT count(*) FROM worker_lease")).scalar() == 1
        command.upgrade(cfg, "0004")
        with engine.connect() as c:
            row = c.execute(ROW).one()
        assert (row[1], row[4], row[10]) == (False, 0, 0)  # erased: strikes, epoch and the block start over
    finally:
        engine.dispose()


def test_the_downgrade_documents_that_it_erases_restrictions():
    text_ = (ROOT / "migrations" / "versions" / "0004_provider_state.py").read_text(encoding="utf-8")
    assert "ERASES every persistent restriction" in text_ and "STOP EVERY WORKER FIRST" in text_


# --- who touches the table ---

def test_only_the_gate_module_reads_or_writes_provider_state_and_nothing_inserts_rows():
    allowed = {"db.py", "provider_gate.py", "network_request_gate.py"}  # model, legacy gate (S6a), capability gate
    sources = sorted((ROOT / "tradeplat").rglob("*.py"))
    users = [p.name for p in sources if p.name not in allowed
             and ("ProviderStateRow" in p.read_text(encoding="utf-8")
                  or "provider_state_row" in p.read_text(encoding="utf-8").lower())]
    assert users == []
    inserting = [p.name for p in sources if "INTO provider_state" in p.read_text(encoding="utf-8")
                 or re.search(r"(?<!class )ProviderStateRow\(", p.read_text(encoding="utf-8"))]
    assert inserting == []  # the row exists only because the migration inserted it: nothing creates it


# --- schema review (S5b) ---

def test_the_migration_row_is_the_allowed_provider_and_the_table_does_not_enforce_names(engine):
    from tradeplat.market_data.provider_state import ALLOWED_PROVIDERS

    with engine.connect() as c:
        names = {r[0] for r in c.execute(text("SELECT provider FROM provider_state"))}
    # ALLOWED_PROVIDERS still holds only binance_spot: the two rows added by 0007 are storage, not yet permitted names.
    assert set(ALLOWED_PROVIDERS) == {"binance_spot"}
    assert names == set(ALLOWED_PROVIDERS) | {"coingecko_rest_metadata", "binance_ws_notify"}
    # The table itself accepts other names (a runtime allowlist, not a constraint, is the identity rule), so any
    # reader must go through validate_provider; migration 0004 is deliberately unchanged for this.
    accepted(engine, "INSERT INTO provider_state (provider, updated_at) VALUES ('other', CURRENT_TIMESTAMP)")


def test_the_revision_history_is_intact_and_0004_follows_0003():  # 0005 (S7) is checked in test_provider_clearance
    from alembic.script import ScriptDirectory

    scripts = ScriptDirectory.from_config(alembic_config())
    chain = [r.revision for r in scripts.walk_revisions()]
    assert sorted(chain, reverse=True) == ["0009", "0008", "0007", "0006", "0005", "0004", "0003", "0002", "0001"]
    assert scripts.get_revision("0004").down_revision == "0003"


@pytest.mark.parametrize("change", [
    "strikes = NULL", "in_flight_epoch = NULL", "manual_block = NULL", "updated_at = NULL",
    "in_flight_holder = NULL, in_flight_until = CURRENT_TIMESTAMP",
    "last_restriction_kind = NULL, last_http_status = 418, last_restriction_at = CURRENT_TIMESTAMP",
    "last_restriction_kind = 'BAN', last_http_status = NULL, last_restriction_at = CURRENT_TIMESTAMP",
    "last_restriction_kind = 'BAN', last_http_status = 418, last_restriction_at = NULL",
])
def test_no_check_lets_a_null_slip_through(engine, change):
    # A CHECK that evaluates to NULL passes in SQL; every one of these must still be refused.
    refused(engine, f"UPDATE provider_state SET {change}")  # noqa: S608


@pytest.mark.parametrize("column", ["ban_until", "cooldown_until", "in_flight_until", "last_restriction_at"])
def test_the_optional_timestamps_may_be_empty_or_set(engine, column):
    if column == "in_flight_until":
        accepted(engine, "UPDATE provider_state SET in_flight_holder = 'h', in_flight_until = CURRENT_TIMESTAMP")
        accepted(engine, "UPDATE provider_state SET in_flight_holder = NULL, in_flight_until = NULL")
    elif column == "last_restriction_at":
        accepted(engine, "UPDATE provider_state SET last_restriction_kind = 'GEO', last_http_status = 451, "
                         "last_restriction_at = CURRENT_TIMESTAMP")
    else:
        accepted(engine, f"UPDATE provider_state SET {column} = CURRENT_TIMESTAMP")  # noqa: S608
        accepted(engine, f"UPDATE provider_state SET {column} = NULL")  # noqa: S608
