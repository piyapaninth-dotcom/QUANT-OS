"""Restore drill on an account that holds trades (M10): SQLite's backup locally, pg_dump and pg_restore where CI
provides PostgreSQL. The source database is only read; every restore goes into a new one."""
# ruff: noqa: SLF001
import os
import shutil
import subprocess

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

from tests.conftest import NOW
from tests.test_paper_exchange_journal import H
from tests.test_paper_journal_sql import sql_make
from tests.test_paper_m5_acceptance import BARS, buy, money
from tests.test_paper_numeric import POL
from tradeplat.backup import check, save
from tradeplat.db import make_sessionmaker
from tradeplat.paper.journal_sql import SqlJournal
from tradeplat.paper.rebuild import rebuild_exchange

COPIES = ("drill_older", "drill_latest")


def pg_tool(name, url, *args):
    u = make_url(url)
    exe = shutil.which(name)
    if exe is None:
        assert not os.environ.get("CI"), f"{name} is missing in CI"
        pytest.skip(f"{name} is not installed")
    subprocess.run([exe, "-h", u.host, "-p", str(u.port or 5432), "-U", u.username, *args],  # noqa: S603
                   env={**os.environ, "PGPASSWORD": u.password or ""}, check=True)


def admin(url, *statements):
    engine = create_engine(url, isolation_level="AUTOCOMMIT")
    try:
        with engine.connect() as c:
            for statement in statements:
                c.execute(text(statement))
    finally:
        engine.dispose()


@pytest.fixture
def backup_and_restore(migrated_db, tmp_path):
    """take(name) backs up now; restore(name) returns the URL of a new database holding that backup."""
    postgres = not migrated_db.startswith("sqlite")

    def take(name):
        if postgres:
            pg_tool("pg_dump", migrated_db, "-Fc", "-f", str(tmp_path / name), make_url(migrated_db).database)
        else:
            save(migrated_db, tmp_path / name)

    def restore(name):
        if not postgres:
            return f"sqlite:///{(tmp_path / name).as_posix()}"
        admin(migrated_db, f"DROP DATABASE IF EXISTS {name}", f"CREATE DATABASE {name}")
        pg_tool("pg_restore", migrated_db, "-d", name, "--exit-on-error", str(tmp_path / name))
        return make_url(migrated_db).set(database=name).render_as_string(hide_password=False)

    yield take, restore
    if postgres:
        admin(migrated_db, *(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)" for name in COPIES))


def snapshot(ex, journal):
    return (journal.genesis, len(journal.entries), journal.head_hash, money(ex), ex._reserved(), ex.halted,
            {s: (p.qty, p.cost) for s, p in ex.positions.items()},
            {k: (o.status, o.filled_qty) for k, o in ex.orders.items()},
            [e.fingerprint for e in ex.risk_events], len(ex.order_events.events), len(ex.fills),
            len(ex.ledger.entries))


def test_a_traded_account_survives_backup_and_restore(cfg, migrated_db, backup_and_restore):
    take, restore = backup_and_restore
    ex, journal, _, genesis = sql_make(cfg, migrated_db)
    assert buy(ex, "t-00000001", NOW)[0].approved
    ex.on_bar(BARS[0])  # partly bought: a position and a waiting remainder
    older = snapshot(ex, journal)
    take("drill_older")
    for bar in BARS[1:]:  # rest of the buy, partial take-profit, stop closes what is left
        ex.on_bar(bar)
    assert not buy(ex, "t-00000002", NOW + 4 * H, proposed_position_size="0.5")[0].approved
    ex.halt(now=NOW + 5 * H, action_id="drill-halt")
    latest = snapshot(ex, journal)
    take("drill_latest")

    for name, expected in (("drill_older", older), ("drill_latest", latest)):
        url = restore(name)
        assert check(url)  # what the operator runs
        sm = make_sessionmaker(url)
        try:
            copy = SqlJournal.open(sm, genesis)  # refuses another genesis
            back = rebuild_exchange(copy, cfg, POL, participation=ex.participation, allowed=frozenset())
            assert snapshot(back, copy) == expected and back.reconcile() == []
        finally:
            sm.kw["bind"].dispose()

    # an older backup also verifies; its head hash is what tells it apart: it is an earlier link of today's chain
    assert older[2] != latest[2] and older[1] < latest[1]
    assert journal.entries[older[1] - 1].entry_hash == older[2]
    assert latest[5] is True and SqlJournal.load(make_sessionmaker(migrated_db)).head_hash == latest[2]
