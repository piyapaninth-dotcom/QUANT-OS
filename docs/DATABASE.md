# Database

## Engines

| Where | Engine | URL comes from |
|---|---|---|
| Local development | SQLite file (`tradeplat.db`, git-ignored, disposable) | `DATABASE_URL` in `.env` |
| Tests | Temporary SQLite file per test | the test fixtures |
| CI | SQLite **and** PostgreSQL 16 (migration tests) | `TEST_POSTGRES_URL` in the workflow |
| Docker Compose | PostgreSQL 16 (`postgres:16.16-trixie`, pinned by digest) | built by `docker-compose.yml` from `POSTGRES_PASSWORD` |

The same SQLAlchemy models (`tradeplat/db.py`) run on both engines. TimescaleDB was reconsidered in Milestone 2 and rejected for now (ordinary PostgreSQL handles the expected candle volume: about 1.1 million rows a year for BTC and ETH at all 8 timeframes). Revisit beyond roughly 100 million rows.

## Tables, revision 0001 (Milestone 1)

| Table | Purpose | Key columns |
|---|---|---|
| `audit_log` | Append-only record of operator and system actions | `at` (indexed), `actor` (server-decided, D-012), `action` (indexed), `detail` (JSON) |
| `risk_decisions` | Every risk-engine decision with its full input and output | `trade_id` (indexed), `approved`, `proposal`, `decision` (JSON), `at` |
| `system_state` | Single row `id=1`: kill switch | `kill_switch`, `kill_switch_reason`, `updated_at` |

Times are stored as `TIMESTAMP WITH TIME ZONE` on Postgres. **SQLite has no timezone type**: it hands back times without the UTC label. Code that compares database times must account for this. CI runs the migration tests on both engines so this kind of difference surfaces.

Constraint names follow a fixed convention (`pk_<table>`, `ix_<table>_<column>`, …), set on `Base.metadata`. Names are therefore identical on SQLite and Postgres, and later migrations can refer to them.

## Market data tables, revision 0002 (Milestone 2.1)

| Table | Key | Holds |
|---|---|---|
| `candles` | `(exchange, symbol, timeframe, open_time_ms)` | One **closed** candle: OHLC, volume, quote volume, trade count, `provider_close_time_ms`, `source`, `fetched_at`, `revision` (1 = as first stored) |
| `market_symbols` | `(exchange, symbol)` | Spot pairs and their trading filters (tick size, step size, min/max quantity, min notional) |
| `tickers` | `(exchange, symbol)` | Latest price snapshot, overwritten each cycle |
| `sync_state` | `(exchange, symbol, timeframe)` | Newest candle stored, last success and attempt, failure count, last error |
| `market_data_issues` | `id` (unique `fingerprint`) | Rejected candles, conflicts and gaps, with the full stored and proposed values |

`worker_lease` (the single-worker lock) arrives with migration `0003`, `provider_state` with `0004`, `provider_state_audit` with `0005`, the signal tables with `0006` and the network authorization tables with `0007`, all described below.

- Times are integer **milliseconds since 1970 (UTC)** (`open_time_ms`), which avoids SQLite's missing-timezone problem. `fetched_at` and similar columns are timezone-aware; `tradeplat.db.as_utc()` makes SQLite and PostgreSQL values agree when reading.
- Exchange, symbol and timeframe are plain strings checked in code. Adding a timeframe needs no migration.
- There are no numeric CHECK constraints (such as high >= low) in the database: on SQLite the numbers are text, so SQL comparisons would be wrong. Validation is in code (`market_data/validation.py`).

### Exact decimals (`ExactDecimal`, D-015)

| | PostgreSQL | SQLite |
|---|---|---|
| Column | `NUMERIC(38,18)` | `VARCHAR(40)` holding canonical text |
| Why | exact | SQLAlchemy's Numeric goes through a float on SQLite, and a NUMERIC-affinity column would turn the text into a float |

Up to 20 digits before the decimal point and 18 after (trailing zeros ignored). Nothing is ever rounded: floats, strings, NaN, Infinity and values that do not fit are refused. SQLAlchemy reports that refusal as `StatementError`, with the original `ValueError` or `TypeError` in `.orig`. **Never compare or add these columns in SQL** (on SQLite `'9' > '10'`); do arithmetic in Python. Beware: Python's own `Decimal` arithmetic (`-x`, `x + 0`) rounds to 28 digits by default; use `copy_abs()` / `copy_negate()` on 38-digit values.

### Candles are immutable (D-015)

`market_data/repository.py` can only **insert** candles. A fetched candle that is already stored is skipped when identical, and recorded in `market_data_issues` (stored and proposed values in full) when different; the stored candle is never overwritten. The same conflict seen again only raises `occurrences` (the fingerprint includes the stored candle's `revision`, so the same proposal against a corrected candle is a new issue).

Contract for callers (D-015 addendum): `store_candles` does **not** check that a candle is closed; the caller must pass only validated, closed candles. Two writers inserting the same slot at once: the first commit wins, the second gets `IntegrityError` and its whole batch rolls back (nothing is overwritten). `lease.store_batch_fenced` rolls back, retries in a fresh transaction and records any difference as an issue (D-018). Corrections use conditional `UPDATE`s (`WHERE revision = …`, `WHERE status = 'OPEN'`) with row-count checks, so two operators cannot both resolve one issue.

This is enforced by the code and its tests, **not by the database**: someone with direct SQL access can still change a row. (A database trigger or a restricted worker role is a possible later hardening.)

### Correcting a conflicting candle (manual, audited)

```powershell
.venv\Scripts\python -m tradeplat.market_data issues list
.venv\Scripts\python -m tradeplat.market_data issues show 1
.venv\Scripts\python -m tradeplat.market_data resolve 1 --keep-stored --reason "Stored value matches two other exchanges"
.venv\Scripts\python -m tradeplat.market_data resolve 1 --use-proposed 0 --reason "Confirmed on the exchange website" --confirm-issue-id 1
```

- A meaningful `--reason` is required (at least 3 words, 15 characters).
- The actor is always `local-operator`. There is no option to name anyone else.
- `--use-proposed` replaces the candle, raises its `revision` by 1, closes the issue and writes an `audit_log` entry holding the reason, the original values and the new values, all in one transaction.
- The original candle stays on file permanently, inside the issue (`stored_values`, never edited or deleted) and in the audit entry.
- Stale issues (the candle changed since) and issues that are already resolved are refused.
- Like the API, the command refuses a database that has not been migrated.

## Worker lease, revision 0003 (Milestone 2.3b)

| Table | Key | Holds |
|---|---|---|
| `worker_lease` | `name` | `holder_id`, `fencing_token` (BIGINT, +1 per acquisition), `acquired_at`, `heartbeat_at`, `expires_at`, `holder_label` (diagnostics) |

- The migration inserts the one row, `market_sync`, free with token 0. The application never creates it: a missing row stops the operation.
- A row is either free (holder and all three times empty) or held (all set); a CHECK constraint enforces this.
- **Using** the lease needs PostgreSQL. SQLite gets the same table so migrations and models can be tested, but the lease functions refuse it.
- **Upgrade:** stop workers, then `alembic upgrade head`, then `alembic current` (expect `0003`). The API also refuses to start until this is done.
- **Downgrade removes the lease state.** The token restarts at 0 after the next upgrade. Never downgrade while a worker is running.

### Sync state (Milestone 2.3c, D-018)

`sync_state` is written only by `market_data/lease.py`, in the same transaction as the candles. `newest_open_time_ms` is the newest usable stored candle, **not** a promise that everything before it is stored: use `stored_gaps()` for that. `consecutive_failures` counts both failed cycles and batches with only conflicts or rejections; `last_error` tells them apart.

## Migrations (Alembic)

A **migration** is a numbered script that changes the database structure. The database records which scripts it has run, in the `alembic_version` table, so every copy of the database can be brought to exactly the same structure without losing data.

- Scripts: `migrations/versions/` (`0001_baseline.py` creates the three tables above; `0002_market_data.py` creates the five market data tables; `0003_worker_lease.py` creates `worker_lease`; `0004_provider_state.py` creates `provider_state` (persistent restrictions, D-020); `0005_provider_state_audit.py` creates `provider_state_audit` (the manual-clearance audit, application-enforced, not tamper-proof); `0006_signal_persistence.py` creates the six signal tables below; `0007_network_authorization.py` creates the four network authorization tables and adds two `provider_state` rows, see the section below). `0008_paper_journal.py` creates the four paper journal tables and `0009` joins the 0007 and 0008 branches. No production migration has been executed by this project.
- Config: `alembic.ini` (contains **no** database URL), `migrations/env.py` (reads `DATABASE_URL`, like the app).

### Migrations are explicit (D-010)

The app **never** changes the schema by itself. At startup it checks that the database is at the latest revision. If not, it refuses to start with:

```
database schema is at revision None, code expects 0009: run `alembic upgrade head`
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

## Signal persistence (migration 0006, D-022)

| Table | Purpose |
|---|---|
| `lifecycle_policies` | Versioned lifecycle policy, stored by canonical text and hash |
| `signal_streams` | One row per stream (the lock target): policy hash, `next_sequence`, change count |
| `signals` | One row per logical signal id |
| `signal_revisions` | Immutable revisions (`signal_id`, `revision_no`); content may repeat (A to B to A) |
| `signal_lifecycle_events` | Append-only events with a unique deterministic `operation_key` |
| `signal_policy_changes` | Audited policy changes, one numbered row per change |

- Written only by `tradeplat/signals/repository.py`, which is **PostgreSQL-only**; SQLite is used for offline schema tests only.
- **Append-only triggers** reject UPDATE, DELETE and TRUNCATE on the history tables (SQLite: `RAISE(ABORT)`; PostgreSQL: plpgsql functions). A guard trigger on `signal_streams` allows `next_sequence` to move forward only and a policy change only with a matching audit row. A database owner or superuser can drop the triggers: this is tamper evidence, not a security boundary.
- **Downgrade erasure guard:** downgrading 0006 is refused while any signal table holds rows, unless `alembic -x confirm_erase_signal_history=yes` is passed.
- **Test-database guard:** the PostgreSQL test fixtures validate that the URL is a throwaway database before they wipe it (`tests/conftest.py`).

## Symbol rules and tickers, latest row only (Milestone 2, D-032)

- `market_symbols` holds one row per exchange and symbol (trading filters); `tickers` holds one latest 24h snapshot per symbol. There is **no ticker history** and **no order-book storage**.
- Both are written only by the lease-fenced functions `store_symbols_fenced` and `store_tickers_fenced` in `market_data/lease.py` (PostgreSQL lease required). The `download` command calls them (D-041).
- A changed symbol rule is updated in the same transaction as an `audit_log` row (action `market_symbol_rules_changed`, old and new values). Other outcomes (unchanged, stale) write nothing; rows are never deleted.
- Prices and quantities use `ExactDecimal`.
- `/api/v1/markets` discovers markets only from `candles` and `sync_state`, reads rules and tickers read-only, and writes nothing.
- These slices added **no migration** (the schema was unchanged since revision 0006 at that time; revision 0007 came later, see the network authorization section).

## CoinGecko metadata is not stored (D-033)

There is no CoinGecko table, migration or `provider_state` row, and `market_symbols` and `tickers` are unaffected. Storing metadata, or a CoinGecko request gate, each needs its own reviewed schema change and migration.

## Stream recovery stores nothing (D-034)

No new table, no migration (the schema is unchanged since revision 0006), no stream-derived candle rows and no stream sequence cursor. Candles remain insert-only; conflicts remain audited issues; operator corrections remain separate. `sync_state` is a high-water mark, not proof of completeness. After a restart the missing slots are re-derived from stored candles.

## Paper journal, revisions 0008 and 0009 (M5, D-023)

| Table | Holds |
|---|---|
| `paper_journal_head` | The one row that moves: newest sequence number, newest hash, writer epoch |
| `paper_journal_entries` | One row per operation, each hashed together with the one before it |
| `paper_journal_evidence` | The records inside each operation (orders, fills, money movements) |
| `paper_journal_conflicts` | Writes that were refused |

Triggers refuse changes to past rows. They and the hash chain are tamper **evidence**: the chain has no secret key,
so someone who can write to the database can rebuild it. Downgrading 0008 erases the journal and is refused while any
journal table holds a row, unless `-x confirm_erase_paper_journal=yes` is passed.

## Backups

Manual only: nothing backs up on a schedule, encrypts a backup or deletes old ones. On Linux a saved SQLite file is readable by its owner only; on Windows, and for the PostgreSQL dump, the folder's permissions apply. A backup holds the database, not `.env`, `config/` or `deployment_id.local` (under Compose it is in the `state`
volume). Without the matching identity file, a restored database refuses network access. Keep a copy of
`config/risk.toml` and `config/paper.toml` with it: a changed one makes the paper account unreadable (D-045). Keep
backups on another disk.

`python -m tradeplat.backup check` verifies the paper journal (hash chain and replay), and prints the last entry hash,
and the kill switch. A valid chain shows consistency, not that nothing is missing: an older
copy also verifies, so compare the hash with the one printed when the backup was made.

**After any restore**, review the provider restrictions before going online: the copy may predate a ban or block
(D-020). The check command does not show them. Under Compose:

```powershell
docker compose exec -T db psql -U tradeplat -c "SELECT provider, manual_block, ban_until, cooldown_until FROM provider_state"
```

For SQLite, run the same `SELECT` on `tradeplat.db` in any SQLite tool. Empty ban and cooldown columns do not prove
the exchange has lifted anything: if unsure, wait before going online.

### SQLite (local)

```powershell
.venv\Scripts\python -m tradeplat.backup save backups\2026-12-30.db   # safe while the app runs; never overwrites
```

Restore: stop the app and every command, rename `tradeplat.db` (keep it), copy the backup to `tradeplat.db`, then run
`.venv\Scripts\python -m tradeplat.backup check`.

### PostgreSQL (Docker Compose)

The dump is written inside the container and copied out, because PowerShell's `>` can damage binary files.

```powershell
New-Item -ItemType Directory -Force backups
docker compose exec -T db pg_dump -U tradeplat -Fc -f /tmp/tradeplat.dump tradeplat
docker compose cp db:/tmp/tradeplat.dump backups/tradeplat.dump
```

Then copy the deployment identity next to it. It exists only once network access has been allowed, and it sits in the
`state` volume (`docker volume ls` shows it as `<project>_state`), which these commands reach through the `api`
container:

```powershell
docker compose cp api:/app/state/deployment_id.local backups/deployment_id.local
(Get-Item backups/deployment_id.local).Length   # must be more than 0; there is no need to open the file
```

Keep the two files together and never edit the identity file or swap it for another installation's. Leave its file permissions
as they are: after a restore the app has to read it.

Restore into a new database, so the old one is kept:

```powershell
docker compose stop api
docker compose cp backups/tradeplat.dump db:/tmp/restore.dump
docker compose exec -T db createdb -U tradeplat tradeplat_restore
docker compose exec -T db pg_restore -U tradeplat -d tradeplat_restore --exit-on-error /tmp/restore.dump
docker compose exec -T db psql -U tradeplat -d postgres -c "ALTER DATABASE tradeplat RENAME TO tradeplat_old" -c "ALTER DATABASE tradeplat_restore RENAME TO tradeplat"
docker compose create api                       # makes the container and `state` volume if they are gone
docker compose cp backups/deployment_id.local api:/app/state/deployment_id.local   # skip if you never had one
docker compose run --rm -T api python -m tradeplat.backup check
docker compose run --rm -T api python -m tradeplat.market_data.network_cli status
```

`status` must not say `refused`. A missing or different identity file is refused: find the file that belongs to this
database, and do not create a new one. If it says `ON`, the copy predates a later revoke or still holds an unexpired
permission, so switch it off, and allow it again only after the restriction review above:

```powershell
docker compose run --rm -T api python -m tradeplat.market_data.network_cli revoke --reason "after restore" --confirm REVOKE
```

Then start the app:

```powershell
docker compose up -d api
```

CI runs these steps under Compose on an empty account (the kill switch is the marker), including losing the `state`
volume and checking that a missing or wrong identity file is refused. `tests/test_backup_drill.py`
restores an account that holds trades, with `pg_dump` and `pg_restore` against CI's PostgreSQL 16, and rebuilds it.


## Network authorization (migration 0007, D-035)

Written by the repositories in `tradeplat/market_data/network_*_repository.py`, which are **PostgreSQL-only for writes**; SQLite is used for offline schema tests only. Migration 0007 grants nothing: it inserts **no** deployment identity, no policy snapshot and no authorization, so a fresh database refuses every real-network capability. Access is off until an operator runs `network_cli allow` (D-038).

| Table | Key | Meaning |
|---|---|---|
| `network_deployment` | `generation` (unique `deployment_id`) | Deployment identity generations; a rotation is a new generation. Checks: generation at least 1, lowercase 36-character id (PostgreSQL also checks the UUID shape), non-empty `provisioned_by` and `reason` |
| `network_policy_snapshot` | `policy_hash` | The exact canonical policy bytes (1 to 4096 bytes), content-addressed by SHA-256, with `capability` (one of the three known) and `max_lifetime_s` (at least 1). PostgreSQL also checks lowercase hex and that the hash equals `sha256` of the stored bytes |
| `network_authorization` | `(capability, epoch)` | One immutable authorization epoch: policy snapshot (foreign key), deployment id (foreign key), `not_before`, `expires_at`, `lifetime_s`, `operator`, `reason`. Checks: epoch at least 1, `expires_at` after `not_before`, non-empty operator and reason |
| `network_authorization_event` | `id` (unique `(capability, epoch, action)`) | Revocations: `action` can only be `REVOKE`; foreign key to the epoch it revokes; one revocation per epoch |

- **Append-only:** triggers refuse UPDATE and DELETE on all four tables, and TRUNCATE on PostgreSQL (SQLite: `RAISE(ABORT)`; PostgreSQL: one plpgsql function). A table owner or superuser can drop or disable them: tamper evidence, not a security boundary.
- **Insert guard on `network_authorization`:** the referenced snapshot must exist for the same capability, `lifetime_s` must not exceed the snapshot's `max_lifetime_s`, and the epoch must exceed the capability's current maximum (a regression guard, **not a lock**; epochs need not be gapless). PostgreSQL additionally requires `expires_at = not_before + lifetime_s` exactly. SQLite does **not** check the exact `expires_at` arithmetic, the hex shape or the SHA-256 match, and proves nothing about concurrency. The repository repeats every rule in application code and serializes writers on the capability's `provider_state` row.
- **`provider_state` marker fields:** the in-flight marker columns (`in_flight_holder`, `in_flight_epoch`, `in_flight_until`; holder and expiry are both set or both empty) come from migration 0004, are written by the capability request gate and are read against the **database clock**. Migration 0007 adds two rows in the safe default state, `coingecko_rest_metadata` and `binance_ws_notify`; `binance_spot` is untouched.
- **Application-enforced, not database-enforced:** that the highest epoch decides, that a revocation applies to the next attempt, that a marker holder is the only one allowed to renew it, and the restriction rules. The revocation and activation audit is not tamper-proof.
- **Downgrade erases the authorization history.** It is refused while any of the four tables holds a row unless `alembic -x confirm_erase_network_authorization=yes` is passed (offline mode always needs it), and the flag never covers provider restrictions: the two added rows are removed only while pristine, and an online downgrade refuses if either holds a restriction, strike, block or marker.
- **Not implemented:** restricted database roles (any role with the URL can write these tables) and operator authentication. Restoring an older database copy rewinds epochs, revocations, deployment generations, restrictions and markers.
- **CI evidence:** 0007 and its guards were verified on PostgreSQL 16 in CI in earlier slices. The scoped-session PostgreSQL tests (C8f-D) are run-level green only; their Pytest summaries were not read.
