"""PostgreSQL-specific checks for 2.1 (the real database, not offline SQL). Skipped locally without TEST_POSTGRES_URL;
in CI they run against the PostgreSQL 16 service and a missing URL is a failure, not a skip.

Tests using `empty_db` run on SQLite as well; those using `postgres_db` are PostgreSQL only.
"""
from decimal import Decimal as D

import pytest
from alembic import command
from alembic.runtime.migration import MigrationContext
from fastapi.testclient import TestClient
from sqlalchemy import Column, Integer, MetaData, Table, create_engine, select, text
from sqlalchemy.exc import DataError, StatementError

from tradeplat.api.main import create_app
from tradeplat.core.config import Settings
from tradeplat.db import Base, alembic_config
from tradeplat.db_types import ExactDecimal

MAX = D("99999999999999999999.999999999999999999")  # 20 integer + 18 fraction digits
VALUES = [MAX, MAX.copy_negate(), D("0.00000001"), D("-0.00000001"), D("0"), D("0.000000000000000001"), D("1")]


@pytest.fixture
def probe_table(empty_db):
    """A scratch table with one ExactDecimal column in an empty database (any dialect)."""
    engine = create_engine(empty_db)
    table = Table("exact_probe", MetaData(), Column("id", Integer, primary_key=True), Column("v", ExactDecimal()))
    table.create(engine)
    try:
        yield engine, table
    finally:
        table.drop(engine)
        engine.dispose()


def test_extreme_and_tiny_values_round_trip_exactly(probe_table):
    engine, table = probe_table
    with engine.begin() as c:
        c.execute(table.insert(), [{"id": i, "v": v} for i, v in enumerate(VALUES)])
    with engine.connect() as c:
        back = [row.v for row in c.execute(select(table).order_by(table.c.id))]
    assert back == VALUES  # Decimal equality is exact: a float or a rounded value would not match
    assert all(isinstance(v, D) for v in back)


def test_the_python_layer_refuses_what_would_be_rounded_or_overflow(probe_table):
    """PostgreSQL would silently ROUND a 19th fraction digit, so ExactDecimal must stop it before the database."""
    engine, table = probe_table
    for bad in (D("0.0000000000000000001"), D("100000000000000000000"), D("NaN"), D("Infinity"), 1.5, "1"):
        with pytest.raises(StatementError), engine.begin() as c:
            c.execute(table.insert().values(id=1, v=bad))
    with engine.connect() as c:
        assert c.execute(select(table)).all() == []


def test_postgres_columns_are_numeric_38_18(postgres_db):
    engine = create_engine(postgres_db)
    try:
        expected = {(t.name, col.name) for t in Base.metadata.tables.values() for col in t.columns
                    if isinstance(col.type, ExactDecimal)}
        assert ("candles", "open") in expected and len(expected) >= 6
        with engine.connect() as c:
            found = {(r.table_name, r.column_name): (r.data_type, r.numeric_precision, r.numeric_scale)
                     for r in c.execute(
                text("SELECT table_name, column_name, data_type, numeric_precision, numeric_scale "
                     "FROM information_schema.columns WHERE table_schema = current_schema()"))}
        assert {k: found[k] for k in expected} == {k: ("numeric", 38, 18) for k in expected}
    finally:
        engine.dispose()


def test_postgres_itself_rejects_more_than_20_integer_digits(postgres_db):
    """The last line of defence if the Python checks were ever bypassed (raw SQL)."""
    engine = create_engine(postgres_db)
    try:
        with engine.begin() as c:
            c.execute(text("CREATE TABLE exact_probe (id integer PRIMARY KEY, v numeric(38,18))"))
        try:
            for too_big in ("100000000000000000000", "-100000000000000000000"):
                with pytest.raises(DataError), engine.begin() as c:
                    c.execute(text("INSERT INTO exact_probe VALUES (1, :v)"), {"v": too_big})
            with engine.begin() as c:  # while the largest legal value is accepted and comes back exactly
                c.execute(text("INSERT INTO exact_probe VALUES (2, :v)"), {"v": str(MAX)})
                assert c.execute(text("SELECT v FROM exact_probe WHERE id = 2")).scalar() == MAX
        finally:
            with engine.begin() as c:
                c.execute(text("DROP TABLE exact_probe"))
    finally:
        engine.dispose()


def test_models_match_the_migrations(migrated_db):
    """`alembic check` as a test, on SQLite and on PostgreSQL: no model change may be missing a migration."""
    command.check(alembic_config(migrated_db))


def test_a_refused_start_leaves_a_revision_0001_database_at_revision_0001(empty_db):
    command.upgrade(alembic_config(empty_db), "0001")
    with pytest.raises(RuntimeError, match="alembic upgrade head"), TestClient(
            create_app(Settings(_env_file=None, app_env="test", database_url=empty_db))):
        pass
    engine = create_engine(empty_db)
    try:
        with engine.connect() as c:
            assert MigrationContext.configure(c).get_current_revision() == "0001"
    finally:
        engine.dispose()
