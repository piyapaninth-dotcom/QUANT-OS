# Database

## Engines

| Where | Engine | URL comes from |
|---|---|---|
| Local development | SQLite file (`tradeplat.db`, git-ignored, disposable) | `DATABASE_URL` in `.env` |
| Tests | Temporary SQLite file per test | the test fixtures |
| CI | SQLite **and** PostgreSQL 16 (migration tests) | `TEST_POSTGRES_URL` in the workflow |
| Docker Compose | PostgreSQL 16 (`postgres:16.16-trixie`, pinned by digest) | built by `docker-compose.yml` from `POSTGRES_PASSWORD` |

The same SQLAlchemy models (`tradeplat/db.py`) run on both engines. TimescaleDB is reconsidered in Milestone 2 if candle volume justifies it (D-013).

## Tables (revision 0001)

| Table | Purpose | Key columns |
|---|---|---|
| `audit_log` | Append-only record of operator and system actions | `at` (indexed), `actor` (server-decided, D-012), `action` (indexed), `detail` (JSON) |
| `risk_decisions` | Every risk-engine decision with its full input and output | `trade_id` (indexed), `approved`, `proposal`, `decision` (JSON), `at` |
| `system_state` | Single row `id=1`: kill switch | `kill_switch`, `kill_switch_reason`, `updated_at` |

Times are stored as `TIMESTAMP WITH TIME ZONE` on Postgres. **SQLite has no timezone type**: it hands back times without the UTC label. Code that compares database times must account for this. CI runs the migration tests on both engines so this kind of difference surfaces.

Constraint names follow a fixed convention (`pk_<table>`, `ix_<table>_<column>`, …), set on `Base.metadata`. Names are therefore identical on SQLite and Postgres, and later migrations can refer to them.

## Migrations (Alembic)

A **migration** is a numbered script that changes the database structure. The database records which scripts it has run, in the `alembic_version` table, so every copy of the database can be brought to exactly the same structure without losing data.

- Scripts: `migrations/versions/` (`0001_baseline.py` creates the three tables above).
- Config: `alembic.ini` (contains **no** database URL), `migrations/env.py` (reads `DATABASE_URL`, like the app).

### Migrations are explicit (D-010)

The app **never** changes the schema by itself. At startup it checks that the database is at the latest revision. If not, it refuses to start with:

```
database schema is at revision None, code expects 0001: run `alembic upgrade head`
```

### Startup sequence: local (PowerShell)

```powershell
.venv\Scripts\alembic upgrade head
```
```powershell
.venv\Scripts\uvicorn tradeplat.api.main:app --host 127.0.0.1 --port 8000 --no-proxy-headers
```

### Startup sequence: Docker Compose

```powershell
docker compose up -d --wait db
```
```powershell
docker compose run --rm api alembic upgrade head
```
```powershell
docker compose up -d api
```

### Useful commands

| Command | What it does |
|---|---|
| `alembic current` | Show the revision the database is at |
| `alembic history` | List all migrations |
| `alembic upgrade head` | Apply all pending migrations (safe to repeat; a no-op when up to date) |
| `alembic check` | Fail if the models and the migrations disagree |
| `alembic upgrade head --sql` | Print the SQL without touching any database |
| `alembic downgrade base` | **Drops all tables.** Development and tests only |

### Changing the schema

1. Edit the models in `tradeplat/db.py`.
2. `alembic revision --autogenerate -m "short description"`. Generate against an up-to-date database.
3. **Read the generated file and fix it by hand.** Autogenerate misses renames and some type changes, and it writes data-destroying "drop + add" where a rename was meant.
4. Run `alembic upgrade head`, `alembic check` and `pytest`. `tests/test_migrations.py` fails if models and migrations disagree, if the history branches, or if a round trip breaks.
5. Never edit a migration that has been committed or applied anywhere. Add a new one.

### Existing databases

When migrations were introduced (2026-12-07), no database with data existed: the dev SQLite file had never been created, and tests use temporary files. A local database created by an older version with `create_all` can simply be deleted (dev data is disposable), or marked as migrated with `alembic stamp 0001` if its tables are identical.

## Backups

Not configured yet (Milestone 10): `pg_dump` for Postgres. The SQLite dev database is disposable.
