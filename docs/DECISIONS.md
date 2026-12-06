# Engineering decisions

One entry per decision that changes scope, architecture or safety. Newest last. Never edit an old entry's decision: add a new entry that supersedes it.

---

## D-001: v1 trades spot only, long-only, no leverage (2026-12-07)

> **Superseded in part by D-011:** the perpetual code was removed rather than kept.

**Decision (product owner).** The first release covers cryptocurrency **spot** markets, long positions only. No leverage, no short selling, no liquidation, no funding rates.

**Why.** Spot is simpler to model and verify: you own the coin or you don't. Perpetual futures add leverage, liquidation and funding, each a source of subtle accounting bugs.

**Consequences.**
- Market data (Milestone 2) uses spot public endpoints.
- The existing perpetual code stays: `MarketType.USDT_M_PERPETUAL`, `liquidation_price`, and the leverage, margin and liquidation checks in `risk.py`, all still tested. A `SPOT` market type will be added next to it (leverage fixed at 1, no liquidation check, no SHORT), so a future version can switch perpetuals back on without a rewrite.
- `docs/DATA_PIPELINE.md` and the futures parts of `docs/RISK_MANAGEMENT.md` carry a note saying they were written for futures.

## D-002: paper trading is the only execution mode; live/testnet paths removed (2026-12-07)

**Decision.** CLAUDE.md, Part 21: no live execution and no exchange trading credentials. The previous design had a gated live path. It is removed rather than kept switched off.

**Removed, and why each item was safe to remove:**

| Removed | Where | Why |
|---|---|---|
| `TradingMode.TESTNET`, `SHADOW`, `LIVE` | `tradeplat/core/config.py` | Each implied a real exchange connection. Remaining modes `DEV`, `BACKTEST`, `PAPER` are all simulated. `TRADING_MODE=LIVE` now fails validation at startup. |
| `live_trading_enabled` setting + its startup guard | `Settings` | A switch for something that no longer exists. |
| `live_trading_enabled = false` | `config/risk.toml`, `RiskConfig` | Same. `RiskConfig` forbids unknown keys, so an old risk file that still contains it fails to load (fails closed). |
| `binance_testnet_api_key/secret`, `binance_live_api_key/secret` | `Settings`, `.env.example` | Exchange trading credentials. The app never asks for them. Stray `BINANCE_*` env vars are ignored (tested). |
| "APP_ENV=test refuses live keys" guard | `Settings` | Guarded fields that no longer exist. |

**Risk control preserved, not weakened.** `risk.py` used to add a `live_trading_disabled_in_risk_config` violation for LIVE mode. It now **raises `ValueError` before evaluating anything** if handed any mode outside `SIMULATED_MODES`. So even a caller that bypasses the enum (for example by passing the string `"LIVE"`) gets no decision object at all. Callers must treat an exception as a rejection.

`/health` still returns `live_trading_enabled`, now always `false`, so dashboards and monitors keep a stable field.

A future live capability would need its own separately designed and reviewed authorization system (CLAUDE.md Part 21). It must not come back as a flag.

## D-003: blank operator token locks protected endpoints (2026-12-07)

**Bug.** `.env.example` shipped `OPERATOR_TOKEN=` (blank). Pydantic reads that as `""`, not "missing". An empty `Authorization` header then matched it, so anyone could read `/audit` and release the kill switch without a password. A header without the `Bearer ` prefix was also accepted.

**Fix** (`tradeplat/api/main.py`, `operator`):
- A blank or whitespace-only token → HTTP 503 "not configured", whatever the request sends.
- The scheme must be `Bearer`. The comparison stays constant-time (`hmac.compare_digest`).

**Tests:** `test_blank_operator_token_locks_protected_endpoints`, `test_blank_operator_token_from_env_file_locks_endpoints`, `test_missing_or_wrong_credentials_rejected`. All 8 fail against the old code and pass against the fix (verified 2026-12-07).

## D-004: AI is a research copilot, never a trade source (2026-12-07)

Deterministic strategies produce signals, the risk engine approves or rejects them, and the paper exchange executes. The AI layer explains, summarizes and compares scenarios. Its output is schema-validated and cannot create, approve or execute orders (CLAUDE.md Part 12). This supersedes the AI orchestrator in `docs/AGENT_DESIGN.md`.

## D-005: keep the `tradeplat/` package and flat layout (2026-12-07)

CLAUDE.md suggests `backend/app/`. Moving every file would churn imports, tests and docs for no functional gain. New modules go under `tradeplat/<module>/` as they are built. The frontend will live in `frontend/` at the repo root. The product name is QUANT OS; the Python package name stays `tradeplat`.

## D-006: build paper execution before the backtester (2026-12-07)

Both need the same fill model (how and when an order fills, fees, slippage). Building it once, in Milestone 5, means backtest results and paper results cannot silently disagree. The backtester (Milestone 6) reuses it. This reorders CLAUDE.md's Milestones 5 and 6.

## D-007: tooling and dependency pinning (2026-12-07)

> **Superseded in part by D-009 and D-013:** Python 3.14 everywhere, and the lock file is now used as a constraints file by Docker and CI.

- **Ruff**: line length 120 (matches the existing code); rules E, F, W, I, B, UP, and S (bandit security rules). `Depends`/`Header` are allowed as defaults (FastAPI idiom). Tests may use `assert` and fake tokens.
- **Mypy**: `strict = true` with the Pydantic plugin, on `tradeplat/`.
- **Dependencies**: `pyproject.toml` holds ranges (`>=tested, <next major`), so compatible bug-fix releases install. `requirements-lock.txt` holds the exact versions tested, for reproducible installs. It was generated on Python 3.15 / Windows. The Docker image (Python 3.12) still installs from the ranges, which is a known gap: Milestone 1 makes the Docker build use the lock file once Docker is available.

## D-008: SQLite until Docker is available (2026-12-07)

There is no Docker on the dev machine. SQLite runs the same SQLAlchemy models. Alembic migrations (Milestone 1) must be added before the first Postgres deploy and before any table holds data worth keeping.

## D-009: Python 3.14 everywhere (2026-12-07)

**Decision (product owner).** The local venv, the Docker image (`python:3.14.10-slim-trixie`) and CI (`3.14.10`) all use Python 3.14.

**Why.** One version means "passes locally" also means "passes in CI and Docker".
- 3.12 is security-fix-only, and NumPy 2.5 already requires Python ≥ 3.12, so 3.12 is about to be left behind.
- 3.13 is out of its bug-fix period.
- 3.15 is only two months old.
- 3.14 is mature and in full support.

Verified before switching: every pinned package, plus pandas, scipy and psycopg, has binary wheels for 3.14 on Windows and Linux. The test suite passed on 3.14 with the unchanged lock file.

**Consequences.** `requires-python = ">=3.14"`; Ruff targets `py314` and Mypy targets `3.14`. The old 3.15 `.venv` was kept until the new environment passed every check.

## D-010: explicit migrations with Alembic (2026-12-07)

**Decision (product owner).** Schema changes are applied only by `alembic upgrade head`, run deliberately. The app never migrates itself. At startup it compares the database revision with the latest migration and **refuses to start** if they differ, with a message naming the command to run.

**Why.** A schema change is a data-affecting operation. Running it silently inside normal startup hides it. It can also race when several processes start together.

**Details.**
- The baseline `0001` was autogenerated from the existing models, reviewed by hand, and verified on SQLite.
- Its Postgres SQL was inspected offline, and CI runs it against PostgreSQL 16.
- `alembic.ini` holds no URL; `migrations/env.py` uses `DATABASE_URL`.
- SQLite runs in batch mode, and constraint names follow a fixed convention.
- `tests/test_migrations.py` covers: round trip, no model/migration drift, a single linear history, data kept on re-upgrade, and refusal of an unmigrated database.
- No existing database held data, so no conversion was needed. See DATABASE.md.

## D-011: spot only, perpetual code removed (2026-12-07)

**Decision (product owner).** v1 keeps no usable perpetual or futures functionality. This supersedes D-001's "keep the perpetual code".

| Removed | Replaced by / why |
|---|---|
| `MarketType.USDT_M_PERPETUAL` | `MarketType.SPOT`, the only value |
| `TradeProposal.leverage`, `estimated_funding`, `derivatives_context` | Spot has no leverage or funding. Proposals carrying these fields are now rejected as unknown fields |
| SHORT trade proposals | Rejected by the schema and again by the engine (`short_selling_not_allowed`) |
| `Position.direction` | A spot holding is always long. "Same symbol and direction already open" became `symbol_already_held` |
| `PortfolioSnapshot.available_margin` | `available_cash` |
| `SymbolRules.maint_margin_rate`, `sizing.liquidation_price` | Spot can't be liquidated |
| Risk checks: leverage ≤ max, margin available, liquidation distance | Leverage and liquidation don't exist in spot. Margin became `insufficient_cash`, which is **stricter**: it requires notional + taker fee + slippage, where margin was notional / leverage |
| `max_leverage`, `min_liquidation_buffer` in `risk.toml` | Their rules were removed; `RiskConfig` rejects them if they reappear |
| `max_data_age_seconds.funding`, `.open_interest` | No derivatives data in spot |

**Added:** an engine-level re-check of market type and direction, with tests that bypass schema validation to prove the engine alone rejects them.

**Fee assumption changed.** `taker_fee_rate` went from 0.05% (a futures fee) to **0.1%**, Binance's standard spot taker fee. This makes sizing more conservative: the maximum size in the test example drops from 0.043 to 0.040 BTC.

**Generic controls kept:** risk per trade, daily/weekly loss, drawdown, exposure, concentration, correlation, concurrent positions, order notional, liquidity, spread, data freshness, exchange filters, duplicates, kill switch.

**Tests.**
- Perpetual-only tests were replaced: leverage-doesn't-change-loss, leverage limit, liquidation distance, liquidation price, short sizing.
- New spot tests: cash including fees, schema-bypass rejection, stale orderbook, spot cash cost, and the rejected perpetual, leverage and funding fields.

Re-adding futures later means a new decision, plus new code and tests.

## D-012: server-controlled audit identity (2026-12-07)

**Decision (product owner).** The audit `actor` is never taken from the request.
- A request with a valid `OPERATOR_TOKEN` is recorded as **`local-operator`**, a fixed identity meaning whoever holds the token on this machine. Real user accounts replace it in Milestone 9.
- An engage without a valid token is recorded as **`unauthenticated`**, plus the source IP address.

The old `actor` body field was removed. If an old client still sends it, it is ignored and never stored. It is deliberately not rejected, because engaging the kill switch must never fail on a request detail. A wrong token on engage still engages; it is recorded as `unauthenticated`.

## D-013: pinned images and actions; PostgreSQL 16 until Milestone 2 (2026-12-07)

- **Docker base image:** `python:3.14.10-slim-trixie@sha256:f57c4c23…`.
- **Database image:** `postgres:16.16-trixie@sha256:ce811508…`, in both Compose and CI. The TimescaleDB image is dropped until Milestone 2 decides whether candle storage justifies it. Docker had never been run on the dev machine, so no existing data volume was affected.
- **GitHub Actions:** pinned to commit SHAs. `actions/checkout` v7.0.1 is `3d3c42e5…`; `actions/setup-python` v7.1.0 is `6d4fd22b…`. Both hashes were cross-checked between `git ls-remote` and the GitHub API.
- **Dependencies:**
  - `requirements-lock.txt` is the full frozen dev environment, used as a **constraints file**: `pip install -c requirements-lock.txt …`.
  - Docker installs only the runtime extras at the locked versions; no dev tools end up in the image.
  - CI installs dev and postgres extras at the locked versions.
  - Linux wheels were verified for every runtime package.
- **Compose:** `POSTGRES_PASSWORD` uses `${…:?}`, so Compose refuses to start when it is unset or empty. There is no default password.
- **Docker hygiene:** `.dockerignore` keeps `.env`, `.git` and local venvs out of the build context.

**Updating a pin:** change the version and the digest/SHA together, in one reviewed commit.

> **Addendum (security review, 2026-12-07):** the recorded `source_ip` was spoofable. Uvicorn trusts `X-Forwarded-For` from 127.0.0.1 by default; this was verified against a live server, which recorded `6.6.6.6`. Every launch command now uses `--no-proxy-headers`: the Dockerfile CMD, README and DATABASE.md. `test_server_launch_commands_ignore_proxy_headers` guards this. The `actor` was never affected.
