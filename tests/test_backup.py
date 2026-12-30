"""Backup and restore of the SQLite database (M10): the paper records survive, and damage is noticed."""
import os
import shutil
import sqlite3
from contextlib import closing

import pytest

from tests.conftest import NOW
from tests.test_paper_cli import BUY, MIN, candle, main, sm  # noqa: F401 - `sm` is a fixture
from tradeplat.backup import main as backup
from tradeplat.db import make_sessionmaker
from tradeplat.paper.journal_sql import SqlJournal


@pytest.fixture
def traded(sm, migrated_db):  # noqa: F811
    if not migrated_db.startswith("sqlite"):
        pytest.skip("file backup is SQLite only; the CI docker job drills pg_dump")
    assert main(BUY, now=NOW) == 0
    candle(sm, 0)
    assert main(["update"], now=NOW + 2 * MIN) == 0
    return sm


def test_a_restored_backup_has_the_same_records_and_keeps_working(traded, tmp_path, monkeypatch, capsys):
    saved = tmp_path / "backups" / "one.db"
    head = SqlJournal.load(traded).head_hash
    assert backup(["save", str(saved)]) == 0
    assert head in capsys.readouterr().out
    assert backup(["save", str(saved)]) == 1  # never overwritten
    restored = tmp_path / "restored.db"
    shutil.copy(saved, restored)
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{restored.as_posix()}")
    assert backup(["check"]) == 0
    maker = make_sessionmaker(os.environ["DATABASE_URL"])
    assert SqlJournal.load(maker).head_hash == head
    candle(maker, 1, high="102500")  # the target is hit after the restore
    assert main(["update"], now=NOW + 3 * MIN) == 0
    assert len(SqlJournal.load(maker).entries) > len(SqlJournal.load(traded).entries)
    assert backup(["check"]) == 0


def test_damage_and_a_wrong_path_are_reported(traded, tmp_path, capsys):
    saved = tmp_path / "one.db"
    assert backup(["save", str(saved)]) == 0
    with closing(sqlite3.connect(saved)) as db, db:
        for (trigger,) in db.execute("SELECT name FROM sqlite_master WHERE type = 'trigger' "
                                     "AND tbl_name = 'paper_journal_evidence'").fetchall():
            db.execute(f"DROP TRIGGER {trigger}")  # damage that got past the append-only guard
        assert db.execute("UPDATE paper_journal_evidence SET record = replace(record, '100050', '100051')").rowcount
    capsys.readouterr()
    assert backup(["check", str(saved)]) == 1
    assert "FAILED VERIFICATION" in capsys.readouterr().out
    assert backup(["check", str(tmp_path / "absent.db")]) == 1
    assert not (tmp_path / "absent.db").exists()
