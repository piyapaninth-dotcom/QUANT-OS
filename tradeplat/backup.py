"""Back up the SQLite database, and check that a backup or a restored database still has intact records (M10).

    python -m tradeplat.backup save backups/today.db   # SQLite only; the app may keep running
    python -m tradeplat.backup check backups/today.db  # a saved file
    python -m tradeplat.backup check                   # the database in DATABASE_URL (use after any restore)

PostgreSQL is saved and restored with pg_dump and pg_restore: docs/DATABASE.md. Restoring is deliberately manual.
"""
import argparse
import os
import sqlite3
from contextlib import closing
from pathlib import Path

from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError

from tradeplat.core.config import Settings
from tradeplat.db import SystemState, make_sessionmaker
from tradeplat.paper.journal import JournalError
from tradeplat.paper.journal_sql import SqlJournal
from tradeplat.paper.readmodel import reconciliation
from tradeplat.paper.recovery import operator_allowlist


def check(url: str) -> bool:
    """Print what the database holds. False when the paper records do not verify."""
    sm = make_sessionmaker(url)
    ok = True
    journal = SqlJournal.load(sm)
    if journal is None:
        print("paper account: none")
    else:
        r = reconciliation(journal, operator_allowlist(os.environ))
        ok = r["reconciled"]
        print(f"paper account: {'verified' if ok else 'FAILED VERIFICATION'}, {r['journal_seq']} entries, "
              f"cash {r['cash']}\nlast entry hash: {r['head_hash']}")
        for problem in r["chain_problems"] + r["projection_problems"]:
            print(f"  problem: {problem}")
    with sm() as s:
        st = s.get(SystemState, 1)
        print(f"kill switch: {'ON' if st and st.kill_switch else 'off'}")
    # not read here: only the request gate may touch that table
    print("after a restore, review the provider restrictions before going online (docs/DATABASE.md)")
    return ok


def _sqlite_path(url: str) -> Path:
    u = make_url(url)
    if u.get_backend_name() != "sqlite" or not u.database:
        raise ValueError("save works on a SQLite file only; for PostgreSQL use pg_dump (docs/DATABASE.md)")
    return Path(u.database)


def save(url: str, target: Path) -> None:
    source = _sqlite_path(url)
    if not source.is_file():
        raise ValueError(f"there is no database at {source}")
    if target.exists():
        raise ValueError(f"{target} already exists; a backup is never overwritten")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.touch(mode=0o600, exist_ok=False)  # owner only; Windows ignores the mode and uses the folder's permissions
    # SQLite's own online backup: a consistent copy even while another process writes, unlike copying the file
    with closing(sqlite3.connect(source)) as src, closing(sqlite3.connect(target)) as dst:
        src.backup(dst)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Save and check database backups.")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("save", help="copy the SQLite database to a new file and check the copy").add_argument(
        "file", type=Path)
    sub.add_parser("check", help="check a saved file, or DATABASE_URL").add_argument("file", type=Path, nargs="?")
    a = parser.parse_args(argv)
    try:
        url = Settings().database_url
        if a.command == "save":
            save(url, a.file)
            print(f"saved {a.file}")
        if a.file is not None:
            if not a.file.is_file():  # SQLite would silently create an empty database here
                raise ValueError(f"there is no file {a.file}")
            url = f"sqlite:///{a.file.resolve().as_posix()}"
        elif url.startswith("sqlite") and not _sqlite_path(url).is_file():
            raise ValueError(f"there is no database at {_sqlite_path(url)}")
        return 0 if check(url) else 1
    except (ValueError, RuntimeError, JournalError, OSError, sqlite3.Error) as e:
        print(f"refused: {e}")
        return 1
    except DBAPIError as e:  # type name only: the message can contain the database password
        print(f"refused: the database could not be read ({type(e).__name__})")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
