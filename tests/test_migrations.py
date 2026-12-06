"""Migrations: round trip, no drift from the models, one linear history, data kept, unmigrated DB refused.

Runs on SQLite always, and on PostgreSQL when TEST_POSTGRES_URL is set (CI provides PostgreSQL 16).
"""
import os

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, inspect, text

from tradeplat.api.main import create_app
from tradeplat.core.config import Settings
from tradeplat.db import Base, alembic_config

TABLES = {"audit_log", "risk_decisions", "system_state"}


@pytest.fixture(params=["sqlite", "postgres"])
def empty_db(request, tmp_path):
    if request.param == "sqlite":
        yield f"sqlite:///{tmp_path / 'm.db'}"
        return
    url = os.environ.get("TEST_POSTGRES_URL")
    if not url:
        if os.environ.get("CI"):  # GitHub Actions sets CI=true: Postgres coverage must not silently vanish there
            pytest.fail("TEST_POSTGRES_URL must be set in CI")
        pytest.skip("TEST_POSTGRES_URL not set (CI runs these against PostgreSQL 16)")
    command.downgrade(alembic_config(url), "base")  # start empty; the CI database is throwaway
    yield url
    command.downgrade(alembic_config(url), "base")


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


def test_app_refuses_unmigrated_database(tmp_path):
    s = Settings(_env_file=None, app_env="test", database_url=f"sqlite:///{tmp_path / 'empty.db'}")
    with pytest.raises(RuntimeError, match="alembic upgrade head"), TestClient(create_app(s)):
        pass


def test_app_starts_on_migrated_database(db_url):
    with TestClient(create_app(Settings(_env_file=None, app_env="test", database_url=db_url))) as c:
        assert c.get("/health").json()["status"] == "ok"
