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

## D-014: supported timeframes and the candle-closure rule (2026-12-07)

**Decision (product owner, Milestone 2 plan).** Exactly eight timeframes exist: `1m 5m 15m 30m 1h 4h 1d 1w`, defined once in `tradeplat/core/timeframes.py`. `INTERVALS` in `schemas.py` is derived from that enum, so the two cannot drift apart.

**Compatibility audit.** `INTERVALS` was used in two places only (its definition and the `TradeProposal` timeframe check). Nothing else in code, tests or docs used `3m, 2h, 6h, 8h, 12h, 3d`. `TradeProposal` now rejects those six. That is stricter, not looser, and no market data would exist for them.

**Time grid (UTC milliseconds).** Days start 00:00 UTC. Weeks start Monday 00:00 UTC (anchor 1970-01-05, because the epoch was a Thursday). UTC has no daylight saving.

**A candle is closed only when** `open + duration + settle <= exchange_now`, with `settle` = 2 s. `exchange_now` is the local clock plus an offset measured against the exchange's server-time endpoint (round-trip midpoint).

**Implemented in 2.0 (pure functions, no worker yet):**
- `measure_offset` refuses a non-positive server time, a clock that went backwards, and a request slower than **2,000 ms**.
- `exchange_now_ms` returns `None` (no exchange time) when there is no offset, when the offset exceeds **60,000 ms** in either direction, when the measurement is older than 10 minutes, or when our clock moved backwards. An offset above **2,000 ms** is flagged `is_suspicious` so the caller can log a warning.
- `closure_state` says CLOSED / FORMING / FUTURE. `normalize_batch` accepts only CLOSED candles, drops FORMING ones and rejects FUTURE ones.
- A wrong-but-plausible server time (within 60 s) can still shift "now" by up to that much. The 2 s margin only covers round-trip uncertainty.

**Not implemented yet (planned for the 2.3 sync worker):** nothing yet *forces* a caller to obey a `None` clock. The worker must store nothing for that cycle, and it must log suspicious offsets.

**Duplicates inside one batch (implemented in 2.0, `normalize_batch`).**
- Copies of a slot are identical only if every value matches, including `provider_close_time_ms`. Source and fetch time do not count.
- Any disagreement is a **conflict**: neither copy is stored (valid or not), and the result lists all copies in arrival order with each copy's own problems.
- Identical copies collapse to one survivor, chosen by earliest `fetched_at`, then smallest `source`. The survivor alone is then validated, so an invalid candle becomes a recorded rejection, never a silent drop. The outcome does not depend on arrival order.
- *Planned for 2.3:* re-fetching a conflicted slot on the next cycle, and recording conflicts in `market_data_issues` (the table arrives in 2.1).

**Value limits (implemented in 2.0).** Candle and ticker numbers must fit `NUMERIC(38,18)`: at most 20 digits before the decimal point and 18 after, ignoring trailing zeros (`tradeplat/core/decimals.py`, reused by the database column type in 2.1). Anything else is `VALUE_OUT_OF_RANGE`, rejected for that candle only.

**Normalisation (implemented in 2.0).** Every timestamp in the market-data models becomes UTC (naive timestamps are refused). A negative zero becomes a plain zero.

**Pre-epoch times are unsupported.** `Timeframe.floor` returns a negative number before the first candle (for weeks, before 1970-01-05). That is never a valid candle.

*(This entry was revised before commit, after the independent review of 2.0.)*

## D-015: exact decimals, immutable candles, audited corrections; closure rule for the 2.3 worker (2026-12-07)

**Decision (product owner, Milestone 2).**

**Exact decimals.** `ExactDecimal` (`tradeplat/db_types.py`): PostgreSQL `NUMERIC(38,18)`, SQLite `VARCHAR(40)` canonical text. At most 20 integer and 18 fractional digits (the shared helper in `core/decimals.py`, also used by candle validation). No rounding: floats, strings, NaN, Infinity and out-of-range values are refused. The migration carries its own frozen copy of the column type, so later changes to the class cannot alter old migrations.

**Immutable candles.** The repository only inserts. Identical copies are skipped; different copies are recorded in `market_data_issues` with the stored and proposed values in full; the stored candle is never overwritten. Issues are deduplicated by a fingerprint (the same conflict seen again raises `occurrences`; a resolved issue stays resolved). Enforcement is in code and tests, not a database trigger.

**Audited correction.** The only code that changes a stored candle is `market_data/corrections.py`, reached by the manual CLI `python -m tradeplat.market_data resolve`. It requires a meaningful reason, always records the fixed identity `local-operator` (`core/identity.py`, no actor option exists), bumps `candles.revision`, preserves the original values in the issue and in the `audit_log` entry, and changes candle, issue and audit entry in one transaction. Stale or already-resolved issues are refused. Replacing a candle also requires repeating the issue id (`--confirm-issue-id`).

**Migration 0002** adds `candles`, `market_symbols`, `tickers`, `sync_state` and `market_data_issues`. `worker_lease` waits for 0003 (Milestone 2.3). The application still never migrates by itself and refuses an unmigrated database.

**Requirement for the 2.3 sync worker (not implemented yet; it extends D-014).**
- A candle is closed only if the settlement rule holds against **both** clocks: `open + duration + settle <= min(exchange_now, local_now)`.
- If either clock is unavailable or not trustworthy (no measurement, implausible or stale offset, local clock moved backwards), **fail closed**: store nothing that cycle.
- Known limitation: this cannot protect against both clocks being wrong in the same direction (both too fast).
- This also covers the earlier concern that a wrong but plausible server time (within the 60 s limit) could close a candle early: it can no longer make a candle look closed before the local clock agrees.
- **Milestone 2.3a (implemented, locally tested; no worker exists yet):** `tradeplat/market_data/trusted_clock.py` provides the pure helper `trusted_now(local_now_ms, offset, previous)`. It defers all offset-trust decisions to `closure.exchange_now_ms`, returns `effective_ms = min(exchange, local)` (give it to `normalize_batch`), or a `ClockRefusal` (`NO_OFFSET`, `OFFSET_NOT_TRUSTED`, `LOCAL_CLOCK_BACKWARDS`, `EFFECTIVE_TIME_REGRESSED`; zero tolerance). The caller keeps `previous` and replaces it only with an accepted result. Regression across a worker restart is not detected. Obeying a refusal is the worker's job (2.3d).

### D-015 addendum: 2.1 follow-up after the independent review (2026-12-07)

**Closure is the caller's job (F3).** `repository.store_candles()` is a persistence layer. It re-checks structure (`candle_problems`) but does **not** decide whether a candle is closed: it will store a candle that is still forming or dated in the future. The caller must pass only candles that already passed validation **and** the closure rule. In 2.3 the worker must enforce `effective_time = min(exchange_now, local_now)`: the settlement rule against both clocks, fail closed if either clock is unavailable or untrustworthy. Because stored candles are immutable, a forming candle that slipped in could only be fixed by the audited correction, which is why this must not be left to chance.

**Concurrent corrections (F1, fixed).** Both writes of a correction are conditional `UPDATE`s with a row-count check: the candle only `WHERE revision = <revision read>`, the issue only `WHERE status = 'OPEN'`. The loser of a race matches 0 rows, raises, and the caller's transaction rolls back (including a candle update that had already succeeded in that transaction). The audit entry is written last, so a refused or stale attempt leaves none. On PostgreSQL the second `UPDATE` first waits for the other transaction's row lock and then re-checks the condition. Callers must use `with session.begin():`.

**Recurring conflicts (F4, fixed).** The fingerprint of a `conflicting_candle` issue now includes the stored candle's **revision**. The same proposed values against a corrected candle open a **new** issue; repeats against the same revision still only raise `occurrences`. (Issues recorded before this change cannot exist: nothing was released.)

**Concurrent insert of the same slot (F2, contract documented; recovery deferred to 2.3).** Today, if two writers insert the same slot at the same moment, the first commit wins; the second gets `IntegrityError` and its **whole batch** (candles and issues) is rolled back. Nothing stored is overwritten, but the failed attempt does not record what the loser fetched. The 2.3 worker must therefore:
1. catch the same-slot uniqueness error;
2. roll the failed transaction back;
3. retry in a **fresh** transaction;
4. re-read the stored candle (the retry then records any difference as a `market_data_issues` row, or skips an identical copy);
5. never silently discard the losing writer's data.
The 2.3 single-worker lease makes this rare, but the retry is still required (a stale worker after a lease takeover). Tested today: the loser's failure, that nothing is overwritten, and that a fresh retry records the difference (`tests/test_market_integrity.py`).

**PostgreSQL note.** `NUMERIC(38,18)` rejects more than 20 integer digits but silently **rounds** a 19th fractional digit. `ExactDecimal` and candle validation are therefore the only guard against excess fraction digits; the database does not catch them.


## D-016: Binance public Spot REST adapter (Milestone 2.2) (2026-12-07)

**Decision (product owner).** A read-only adapter for Binance's public Spot market data, behind a provider-neutral interface (`market_data/providers/base.py`). It returns data; it never stores it, never decides a candle is closed and never touches sync state. Those belong to 2.3.

**Approved choices.** Synchronous `httpx.Client`; default host `https://data-api.binance.vision`, `api.binance.com` allowed only when chosen explicitly, **no automatic failover**; local weight budget 1,200 per minute (the exchange allows 6,000); a malformed kline row rejects its whole page; exactly 12 fields per kline row; explicit symbols only for exchange information and tickers (at most 20, no fetch-all); `trust_env=False`, redirects off, TLS verification on; constructor arguments only (no change to `core/config.py`, no new setting); a test-session guard that blocks every non-loopback connection.

**What the code can do.** Four public GET paths only: `/api/v3/time` (weight 1), `/api/v3/exchangeInfo` (20), `/api/v3/klines` (2), `/api/v3/ticker/24hr` (2 for up to 20 symbols). Anything else is refused before a request is made, as are authentication-style parameters. There is no method that places an order or reads an account, and no credential can be passed. The provider package may import only `tradeplat.core` and `tradeplat.market_data` (tested).

**Behaviour worth remembering.**
- `end_ms` is an **inclusive upper bound on a candle's open time**; `start_ms` and `end_ms` must lie on the timeframe grid. Pagination uses `limit=1000`, is bounded by `max_pages` (default 200, hard cap 500) and `max_candles`. `max_candles` is an exact cap: each request asks for `min(1000, candles still allowed)`, and a reply with more rows than asked for is rejected as malformed. A truncated result gives `next_start_ms` (the open time after the last candle returned) so a later call resumes with no gap or overlap.
- Prices arrive as strings and become `Decimal` straight from the text. A JSON number with a point or exponent is refused (no float can exist). The response-size limit is enforced while the body is read.
- Retries (timeouts, connection errors, 500/502/503/504, 429) are bounded: 3 retries, exponential backoff with bounded jitter. The 30 s deadline covers the whole call: backoff sleeps, weight-budget waits, and the connect, read and body-streaming time of every attempt (each request's timeouts are capped to the time left). `Retry-After` is honoured up to 60 s, otherwise `RateLimited` is raised without sleeping. HTTP 418 is never retried and blocks further calls (checked before every attempt) without any request until the ban time; HTTP 451 is raised and never bypassed.
- Duplicates and out-of-order rows are passed on untouched; `normalize_batch` deals with them. The newest candle is normally still forming and is returned like the others.
- `server_time()` uses `closure.measure_offset` and additionally rejects an implausible offset (`ClockMeasurementRejected`). The 2.3 rule `min(exchange_now, local_now)` is **not** applied here.
- Unusable symbol rules (missing filters, non-positive tick or step, `min_qty > max_qty`, negative notional) come back as rejections with a reason, never as a silently defaulted value. A zero minimum notional is valid because the risk rules allow it.

**Public probe, run once on 2026-12-07 from the development machine (`scripts/binance_probe.py`, 6 GET requests per host, 12 in all).**

| Endpoint | `data-api.binance.vision` | `api.binance.com` |
|---|---|---|
| `/api/v3/time` | 200 | 200 |
| `/api/v3/exchangeInfo` (BTCUSDT, ETHUSDT) | 200 | 200 |
| `/api/v3/klines` 1h, 1d, 1w | 200 | 200 |
| `/api/v3/ticker/24hr` (explicit symbols) | 200 | 200 |

No 418 or 451 was seen on either host, so nothing is known about how Binance answers a rate-limit or location refusal from this machine: those paths are tested only with mocked replies. Measured clock offsets were +114 ms and -40 ms.

Observed facts (recorded fixtures: `tests/fixtures/binance/recorded/`):
- Weights match the documentation exactly (the used-weight header rose by 1, 20, 2, 2 per call). The header `X-MBX-USED-WEIGHT-1M` is present on both hosts.
- `rateLimits` lists `REQUEST_WEIGHT` 6,000 per minute.
- The two hosts returned identical symbol filters. The filters are `PRICE_FILTER`, `LOT_SIZE` and **`NOTIONAL`** (not `MIN_NOTIONAL`); the adapter reads `NOTIONAL` first and falls back to `MIN_NOTIONAL`.
- Klines: 12 fields per row; `endTime` is inclusive on the open time; the close time equals open + length - 1; daily and weekly candles sit on the UTC and Monday grids that `timeframes.py` defines.
- `ticker/24hr` with an explicit `symbols` list returns a list; bid and ask are present; `closeTime` is the end of the 24-hour window, **not** the current time, so it must not be used as a clock.
- Neither host showed a limitation for these four endpoints.

**Known limitations.** The local budget counts the larger of our own sends and the exchange's last reported count plus anything we sent after that report. The ban state and the weight budget live in memory, so a restart forgets them (2.3 must persist what matters). The local budget cannot see other programs sharing the IP, except through the exchange's own used-weight header. The 2026-03-27 changelog says some endpoints cost weight 0 on success; we still charge the documented weight (more cautious). An empty order book appears as bid and ask of 0, which `ticker_problems` reports. The transport is not thread-safe: 2.3 must use one transport per worker thread or add locking. HTTP 418, 451 and 429 handling is tested only with mocked replies (the probe never saw them). The adapter has only run against mocked replies and two single-shot probes, never a long unattended run.

## D-017: worker lease and fenced writes (Milestone 2.3b) (2026-12-08)

**Status.** Milestone 2.3b passed PostgreSQL 16 integration testing in GitHub Actions run #7 on the feature branch `feat/milestone-2.3b-lease` (commit `f013a9f`): 966 tests passed, none failed or skipped, including the transaction-identity, locking and concurrency tests in `tests/test_lease.py`. It was later fast-forward merged into `main` (`0753a4f`). The tests support the guarantee below for the cases they cover; they do not prove it for every timing. No worker exists.

**Decision (product owner).** One row, `worker_lease.market_sync` (migration 0003), decides who may write. PostgreSQL's clock decides expiry (`clock_timestamp()`, read after the row lock). Lease 60 s, intended renewal every 15 s; lock, statement and idle-in-transaction timeouts 5 s, 10 s, 15 s. Every acquisition raises `fencing_token`; renewal and release do not. An expired lease cannot be renewed.

**Transaction ownership.** `market_data/lease.py` offers `acquire`, `renew`, `release` and `store_batch_fenced`. None takes or returns a session or connection. The module opens the transaction (READ COMMITTED), locks the lease row, checks holder, token and expiry, runs `repository.store_batch`, checks again, and alone commits or rolls back. `repository.py` must never commit, roll back, close or begin (tested).

**Guarantee.** A write made through `store_batch_fenced` cannot commit after a successor has acquired the lease, because the successor needs the row lock the write holds.

**Failures.** `LeaseLost`: stop and exit. `LeaseRowMissing`, `LeaseBackendError`: refuse. Database errors pass through; the lease module has then committed nothing, but data that misused code committed by itself (see below) stays stored whatever error follows. `CommitOutcomeUnknown`: the connection failed at COMMIT; nothing is retried automatically.

**Known limitations.**
- A commit may land slightly after `expires_at`, before any successor can acquire.
- Not fenced: writes through another session, use of the private guard, direct SQL, requests to the exchange.
- A database restore or failover to an older copy rewinds the lease row.
- PostgreSQL 16 has no whole-transaction timeout: a very long chain of short statements delays a successor (and is rolled back if it ends after expiry).
- **Unsupported internal misuse:** raw `COMMIT`/`ROLLBACK` SQL or `Session.connection().commit()` inside the write. It is detected only when the write returns (if the write raises first, the id is never checked). Data it already committed cannot be undone, and statements it sends or flushes before returning run without the lock or timeouts; a second raw `COMMIT` would store them.

**Transaction-boundary guard (added after independent review, option B).**
- A `before_commit` listener on the guard's own session refuses `Session.commit()` during the write, before anything is sent; a caught and ignored refusal still fails the whole write.
- The guard records PostgreSQL's transaction id (`pg_current_xact_id()`) after locking the row, and requires the same id (`pg_current_xact_id_if_assigned()`) **before** the final flush and again after it.
- The id query runs under `no_autoflush`. SQLAlchemy otherwise flushes pending changes before any query, which would send them before the check.
- The final lease check locks and **re-reads the row from the database** (`populate_existing`), not from the session's cache.
- A static test allows `repository.py` only `scalar`, `scalars`, `add`, `add_all` and `flush` on its session, and only `select` and `Session` from SQLAlchemy. It catches accidents, not deliberately dynamic code.
- The listener, check order and wiring are tested locally on SQLite with fake transaction-id SQL functions. Real ids, raw SQL, locks, expiry and concurrency are covered by the PostgreSQL tests, which passed in CI run #7.

**Deferred.** The worker loop and its renewal timer, polling, sync-state updates (they belong inside the same fenced transaction), the same-slot `IntegrityError` retry (still required in 2.3, D-015 addendum), and `provider_state`.

## D-018: safe repository writers (Milestone 2.3c) (2026-12-08)

**Status.** Milestone 2.3c passed PostgreSQL 16 integration testing in GitHub Actions run #10 on the feature branch `feat/milestone-2.3c-sync-writers` (commit `f875f6e`): 1056 tests passed, none failed or skipped, including the PostgreSQL tests in `tests/test_sync_writers.py` and `tests/test_lease.py`. It has since been merged into `main` (`10c3520`), where GitHub Actions run #12 passed. The tests support the behaviour below for the cases they cover; they do not prove it for every timing. No worker exists. No migration was added.

**Same-key retry.** `store_batch_fenced` retries when PostgreSQL reports a unique violation (SQLSTATE 23505) on `pk_candles` or `uq_market_data_issues_fingerprint`, using the constraint name from the driver, never the message. At most 3 attempts in all, no delay. The failed attempt is fully rolled back first; each attempt is a new fenced transaction with a new lease check. The stored candle is never overwritten. `LeaseLost` and `CommitOutcomeUnknown` are never retried. Two fenced writers cannot collide (the lease row serializes them), so this is a backstop against writers outside the fence.

**Series.** `store_batch_fenced` now requires `series=(Exchange, symbol, Timeframe)` and refuses a batch holding any other series. Candles, issues and `sync_state` commit together. The sync row is read before the writes and changed after them, so no query flushes early past the transaction-id check.

**Outcome of a committed batch.** Unhealthy when `inserted + already_stored == 0` and there is at least one conflict or rejection (`StoreResult.no_usable_candle`). No exception is raised, because that would roll the issues back.

| | Healthy (including empty or forming-only) | Unhealthy |
|---|---|---|
| `newest_open_time_ms` | newest inserted or identical candle, never backwards | unchanged |
| `last_attempt_at` | now | now |
| `last_success_at` | now | unchanged |
| `consecutive_failures` | 0 | +1 |
| `last_error` | cleared | counts only |

An empty batch being "healthy" does not show that a future worker is asking for the right candles.

**Failures.** `record_sync_failure_fenced(engine, lease, series, error)` counts a rolled-back cycle in its own fenced transaction. It stores the exception class name, plus the endpoint path for provider errors, never the message. It refuses `CommitOutcomeUnknown`. A caller must not call it for an unhealthy committed batch (already counted).

**Limitations.**
- `newest_open_time_ms` is a high-water mark, not proof that earlier candles exist.
- A repeated issue keeps the first copy's provenance and only counts the repeat.
- After 3 failed attempts or an unknown outcome the batch is only in the caller's memory.
- A resolved "keep stored" conflict that keeps arriving alone counts as a failure every time.

**Required of the later gap-recovery and worker milestones** (not done by the 2.3d cycle, D-019). Find missing slots with `stored_gaps()`, not the high-water mark; scan older history too, not only a recent window; page through a fetch with the provider's `next_start_ms`; configure a history start (a hole before the first stored candle is otherwise invisible).

**Deferred.** Worker loop, polling, gap recovery, ticker and symbol writers, `provider_state`.

## D-019: one bounded, offline ingestion cycle (Milestone 2.3d) (2026-12-08)

**Status.** Implemented in `tradeplat/market_data/ingestion_cycle.py` on `feat/milestone-2.3d-ingestion-cycle`; local checks passed. Milestone 2.3d passed PostgreSQL 16 integration testing in GitHub Actions run #14 on the feature branch (commit `0c30f22`): 1191 passed, 0 failed, 0 skipped, including its tests for takeover and expiry during a fetch, renewal, lock timeout, rollback, lost commit and full-window storage. The earlier run #13 failed on two tests that shared a fake clock between database runs; a separate test-only commit fixed this, with no production-code change. Merged since: `d62a6d4` and `0c30f22` are contained in `main` (verified with `git branch --contains` at `c88e173`). A CI run on `main` after the merge is not recorded here. The tests support the behaviour below for the cases they cover; they do not prove it for every timing. No migration or dependency was added.

**Offline use only.** `run_ingestion_cycle(engine, lease, replies, *, local_ms, previous=None)` accepts only a plain synchronous Python function (`def` or `lambda`) as `replies`, and builds its own transport over `httpx.MockTransport`. Bound methods (such as a client's `send`), callable objects, `functools.partial`, async functions, clients, transports and adapters are refused before any work. Nothing in the application or `scripts/` imports it. The reply function is trusted test code: the check is **not a sandbox**, and a function deliberately written to use the network will reach it. Live Binance ingestion is not authorized; `provider_state` is required before any future live operation.

**Scope.** Fixed: BINANCE, BTCUSDT, 1m, the last 1,440 safely closed slots. At most two candle pages. Every cycle asks for the whole window; it does not resume from the stored high-water mark.

**Clock.** One offset per cycle. Candles are judged against `min(first.effective_ms, ceiling - MAX_ROUND_TRIP_MS // 2)`, where `ceiling` is the exchange time at the moment of the measurement, so a local clock that jumps forward later cannot widen the window. The clock is checked again after the fetch; a refusal stores nothing. `CycleOutcome.clock_history` is the last accepted result, kept only to detect a later regression, never a current time. **Assumed, not proven:** Binance's server time is accurate and does not go backwards, and its candles are final within 2 seconds.

**Storage and lease.** The caller acquires and releases. The cycle renews before the server-time request, before each page and before storing, and writes through `store_batch_fenced`. A failure on any page discards everything fetched. Missing slots in a completed fetch are reported, not repaired.

**Failures.** Clock refusal, provider error, incomplete pagination, an empty reply and a database error are recorded once with `record_sync_failure_fenced`, without renewing first. If recording fails, `failure_recorded` is false and `record_error` names the class. `LeaseLost`, `CommitOutcomeUnknown` and programming errors are raised and not recorded. A conflict-only or rejection-only batch is already counted by the writer.

**Limitations.**
- No live ingestion, worker, scheduler or polling. No real data is collected.
- `provider_state` (persisting bans and wait times) is required before any live use.
- An outage longer than 24 hours leaves a hole; gap recovery is later work.
- After a restart `previous` is empty, so a local clock moved back in between is not detected.
- If `CommitOutcomeUnknown` is raised, that cycle's clock result is lost to the caller.

## D-020: persistent provider restrictions, `provider_state` (2026-12-09)

**Status update (2026-12-10): D-020 is merged into `main`** (`c9bf294` is an ancestor of `origin/main`). Wherever the text below says "NOT merged", "local working tree only" or "not committed", it is a historical statement from the date it was written and is superseded by this note.

**Status (updated 2026-12-09, S8): the design below was written first; S1b to S7 are now implemented and CI-verified on the feature branch `feature/p23-provider-state-safety` at `c9bf294` (GitHub Actions run #19, 2026-12-09: PostgreSQL 16.16, 1704 passed, 0 failed, 0 skipped; ruff, mypy strict, Alembic comparison, pip-audit and the Docker build and health check all passed). NOT merged into `main`, NOT production-ready, no live Binance ingestion. Where the text below says "proposed", "NOT created" or "none started", read the final status section at the end of this decision.** No live Binance ingestion is authorized. The design was worked out read-only from the source at `main` / `c88e173` and approved for implementation planning by the architecture review in the ChatGPT loop; the product owner authorized that session. Constants below are provisional and are to be confirmed by offline tests. Implementation proceeds in small offline-tested steps (S1b, S2 to S8 below), each reviewed before the next.

**Why.** Today (VERIFIED in `providers/http.py`): the 418 ban timer uses `time.monotonic` inside one `Transport` object; 429 is retried in-call and remembered nowhere; 451 is raised once and remembered nowhere; the weight budget is in memory. A restart forgets all of it. When retries run out, a 429 raises `RateLimited` with the next local backoff delay (at most about 8 s), which is not a provider cooldown and must never be persisted as one.

**Known hazard in the original transport, fixed in the local working tree only (S1b).** `_header_int` accepts `0`, so `Retry-After: 0` made a 418 set a ban of 0 s (nothing was remembered) and a 429 retry at once, up to 4 requests back to back. Offline tests reproduced it, and `providers/http.py` now gives any present but unreadable value a long in-memory wait (418: 3600 s; 429: raised at once with 900 s). The fix is NOT committed, merged or CI-verified, and `provider_state` is still NOT IMPLEMENTED.

**What can and cannot be guaranteed.** Local guarantee: a restriction that was committed is durable and never shortened; at most one live marker holder exists; every gate error fails closed. It is a best-effort local safety guarantee, not perfect fencing: (1) a database check followed by an HTTP send is not atomic; (2) a crash after a reply but before the commit loses that restriction (bounded delay of one marker lifetime, not crash-proof); (3) a process suspended between a committed check and the send can send once after losing ownership; (4) provider behaviour (429/418 semantics, ban length, `Retry-After` format, whether the two hosts share an IP ban) is UNVERIFIED, since no 418, 429 or 451 was ever observed (D-016); (5) a restored older database copy rewinds restrictions; (6) code that bypasses `Transport` (direct `httpx`, a `MockTransport` subclass) is not stopped by the gate.

**A. In-flight marker (cycle-held, re-proven before every attempt).**
- Marker = `in_flight_holder` (fresh uuid per gate session), `in_flight_epoch` (BIGINT, +1 on every acquisition, never reused) and `in_flight_until`.
- Every HTTP attempt, including retries, first runs `check()`: one PostgreSQL transaction (READ COMMITTED, lock timeout, row `FOR UPDATE`, database `clock_timestamp()` read after the lock). In order: row missing, manual block, active ban, active cooldown, live foreign marker: each refuses. Otherwise it acquires or extends the marker (`TTL = deadline_s + 30 s`, 60 s with defaults) and commits. A send is allowed only after that commit succeeded and only inside a local send-by guard (best effort, monotonic and wall clock, UNVERIFIED across platforms).
- An expired or displaced holder cannot silently resume: once a gate session has held the marker and finds it expired or replaced, the session is dead and raises; the caller must create a NEW gate session with a new holder id, which then goes through the full check again. A stale worker therefore never sends on an old claim.
- `finish(outcome)` clears the marker only if holder and epoch match and it is still live; otherwise it writes nothing and logs a warning. A known success also resets strikes. A late 200 resets nothing.
- Unknown outcomes: a timeout or other transport error after the request may have been sent is an UNKNOWN outcome. The marker is kept until it expires, including after retry exhaustion; it is never cleared as an ordinary failure. Only failures proven to happen before any send (gate refusals, local validation) count as known.
- Restrictions seen in late responses are still recorded (`record()` needs no ownership and only extends). Candle data from a late response is protected by the lease fencing, not by `provider_state`.
- An expired, never-cleared marker is overwritten with a logged warning; no automatic penalty cooldown (it cannot be told apart from an intentional unknown-outcome marker).
- An unknown commit outcome of a `provider_state` write blocks further requests in that process until a fresh read of the row succeeds.

**B. Persistent restrictions (state is derived, not stored).** Stored: `manual_block`, `ban_until`, `cooldown_until`, `strikes`, `last_restriction_kind`, `last_http_status`, `last_restriction_at` (history only, never used to allow or refuse) and the marker fields. The effective restriction at the database time is derived: manual block, else active ban (418), else active cooldown (429), else clear. Nothing is ever "downgraded": an expired column simply stops counting. `ban_until` and `cooldown_until` only ever change to `GREATEST(existing, new)`.
- 418 sets `ban_until`; 429 sets `cooldown_until`; 451 sets `manual_block`, cleared only by an audited manual command with a written reason (it touches nothing else).
- Strikes: +1 only when a 429 or 418 is recorded while NO restriction is active (once per episode); never on a restriction recorded during an active one. Reset to 0 only by a successful finish with proven ownership and no active restriction. Expiry alone does not reset.
- A restriction is written BEFORE the exception is raised and before any other request. There is no in-call retry after a 429 any more (5xx, timeouts and connection errors keep their bounded retries). If the write fails, the process blocks further requests (fail closed).

**C. `Retry-After` and waits.** Parse result is one of ABSENT, VALID(n) (1 to 9 ASCII digits, n >= 1) or UNREADABLE (present but anything else: `0`, HTTP-date, text, several values, 10 or more digits). Local escalation for 429 is `min(3600, 60 * 2^strikes_before)`; for 418 it is a floor of 120 s. ABSENT gives the local value. VALID(n) with n up to 604800 s (7 days) gives `max(n, local)`: an explicit provider duration is never capped or shortened. A VALID value above 7 days is an escalation trigger, not permission to forget it: it sets a manual block that stays until explicitly cleared (the requested value is kept as a diagnostic for the reviewer). UNREADABLE gives `max(local, 900)` for 429 and `max(local, 3600)` for 418 (deliberately long), and `Retry-After: 0` is UNREADABLE. HTTP-date is not parsed in v1. Waits are independent of the 30 s call deadline: the call records and raises at once.

**D. Transport and enforcement.**
- A `Transport` that can reach the real network must be constructed with a gate; the rule lives in `Transport.__init__`, not only in `make_transport`. `httpx.MockTransport` instances may omit it, so offline tests and the 2.3d cycle keep working. Residual: a `MockTransport` subclass or direct `httpx` use bypasses it (same "trusted test code, not a sandbox" caveat as D-019).
- The gate is checked inside the `get_json` attempt loop next to `_refuse_while_banned`, before the weight budget, on every attempt. Its time counts inside the 30 s deadline. Any gate error (missing row, missing table, database down, lock timeout, non-PostgreSQL backend) means no request.
- The gate is a small protocol in `providers/` with no database import (existing security tests: no database in `providers/`, `Transport` public methods stay `get_json` and `close`, forbidden words). The PostgreSQL implementation lives outside `providers/`. Gate refusals carry `request_sent = False` and are not counted as exchange sync failures.
- `scripts/binance_probe.py` is retired until it can use an enforced gate. No bypass flag.

**E. Database (proposed, migration NOT created).** One row `binance_spot`, shared by both allowed hosts (conservative: whether bans are per IP across hosts is UNVERIFIED), inserted by the migration and never auto-created; a missing row means refuse. Columns as in B and A, plus an optional diagnostic requested-duration column. Portable DDL so the SQLite migration tests keep working; the gate itself needs PostgreSQL, and the default SQLite configuration therefore cannot run it (fails closed). Provider-state transactions are separate short transactions, independent of the `market_sync` lease and of candle storage; no transaction is open during an HTTP request. The private lease helpers stay unchanged: a separate transaction helper is used first. Downgrading the migration erases active restrictions: stop every worker first.

**F. Implementation order (each step independently verified; none started).** S1 this documentation. S1b offline fix for `Retry-After: 0` with tests. S2 gate protocol, error types, `request_sent`. S3 pure decision function and tables with table-driven tests (no database). S4 transport wiring with a fake gate (tests that expect 429 sleep-and-retry change; `tests/test_ingestion_cycle.py` builds `make_transport()` with no arguments at collection time and must change). S5 migration 0004, model and SQLite constraint tests. S6 PostgreSQL gate and concurrency/crash tests in CI. S7 manual-clearance command. S8 documentation and a full CI run. Out of scope throughout: live ingestion, worker, scheduler, polling, gap recovery, Milestone 2.3e.

**D-020 progress, local working tree only (NOT committed, merged or CI-verified; the PostgreSQL gate and migration are still NOT IMPLEMENTED).** S1b: `Retry-After: 0` fixed in memory. S2: `RequestGate`, `RestrictionKind`, `GateOutcome`, `ProviderGateUnavailable` and `request_sent` in `providers/base.py`. S3: pure policy in `market_data/provider_state.py`, no caller yet. S4: `Transport` and `make_transport` take a keyword-only `gate`. S4b (trust boundary): any transport that is not an `httpx.MockTransport` is refused at construction, WITH OR WITHOUT a gate (after URL validation), because a structurally valid test double cannot be told from the real gate (`isinstance(gate, RequestGate)` proves nothing about security); real-network construction stays disabled until the PostgreSQL gate and a real trust rule exist (S6). No bypass flag. The gate is checked before every attempt, after the local ban check; a refusal or any gate exception sends nothing and is `request_sent=False`. 429, 418 and 451 are passed to `gate.record` before the error is raised (the explicit `RetryAfter` value: ABSENT, VALID with seconds, or UNREADABLE; the type and `classify_retry_after` live in `providers/base.py` and the policy uses the same ones); a recording failure raises `ProviderGateUnavailable(request_sent=True)` and latches that `Transport` object shut (no reset; a new object has a fresh latch, which is NOT recovery: the unsaved restriction is lost, D-020 limit 2, and only a gate that persists state can protect a new transport). A 429 is no longer retried in-call (its `retry_after_s` is the header value, 60 s if absent, 900 s if unreadable); 5xx and timeouts keep their bounded retries. **Integration requirement left open:** the transport never calls `gate.finish`. The marker is cycle-held, so the future gate session owner must call `finish(SUCCESS | FAILED | UNKNOWN)` at the end of a cycle (UNKNOWN after any timeout). `scripts/binance_probe.py` is retired: its code was removed, it imports only `sys` and exits 2 at once.

**D-020 S5 (local working tree only; migration NEVER run against a real database, only against throwaway test databases): migration `0004_provider_state` and `ProviderStateRow` in `tradeplat/db.py`.** One table, one row `binance_spot` inserted by the migration (the application never creates it; a missing row means refuse). Columns as in D-020 B and A, plus `requested_wait_s` (diagnostic, must be positive) and a required `updated_at`; CHECK constraints: strikes and epoch not negative, marker holder and expiry both set or both empty, the three history columns (kind, status, time) all set or all empty with only the pairs RATE_LIMIT/429, BAN/418, GEO/451, positive diagnostic duration. Lesson recorded: a CHECK that evaluates to NULL passes, so every branch tests `IS [NOT] NULL` first (a first draft let a history time without a kind through; the tests caught it). Strikes are a 32-bit integer; S5b resolves the mismatch: the policy saturates at `MAX_STRIKES = 2147483647` (never wraps, never resets, the wait stays at its 3600 s cap) and refuses an input state outside 0..MAX_STRIKES. Provider identity (S5b): the table accepts any name, so the gate must use `validate_provider` (exact case-sensitive match with `ALLOWED_PROVIDERS = {binance_spot}`, no trimming, no fallback) and `require_state` (a missing row refuses and is never created or read as clear); migration 0004 is unchanged. The table is storage only: nothing reads or writes it until S6, and `downgrade` ERASES every restriction (stop every worker first; never run it against an operational database automatically).

**D-020 S6a (local working tree only; PostgreSQL tests written but NOT run: they skip without `TEST_POSTGRES_URL` and have never been executed):** `tradeplat/market_data/provider_gate.py` holds `PostgresRequestGate`, a `RequestGate` over the `provider_state` row; the decisions are the pure `authorize_request` (and the existing `record_restriction`, `finish`) in `provider_state.py`. Each call is one short READ COMMITTED transaction with lock, statement and idle timeouts, the row locked FOR UPDATE, and time from `clock_timestamp()` after the lock; `check` commits the marker before returning, so no transaction is open during a request. One gate object is one session with its own holder id: a session that lost its marker, or whose commit outcome is unknown, is ended for good (`SessionLost`), and a new session waits out one marker lifetime (deadline + 30 s). `record` needs no ownership, works after expiry, only extends, and fails closed as `request_sent=True`; `finish` always ends the session, never clears another's marker, keeps the marker on UNKNOWN, and LOGS (does not raise) database failures so it cannot mask the caller's error. Constructor: PostgreSQL only, allowlisted provider only, connects to nothing. Not done: no send-by guard, no transport wiring (real-network transports stay refused), no manual-clearance command (S7), no worker. Open: the unknown-commit-blocks-the-process rule of D-020 is implemented per session (the dead session cannot be reused; a new one is blocked by the live marker), not process-wide.

**D-020 status after S8 (2026-12-09). CI-verified on the feature branch `feature/p23-provider-state-safety` at `c9bf294` (GitHub Actions run #19, 2026-12-09: PostgreSQL 16.16, 1704 passed, 0 failed, 0 skipped; ruff, mypy strict, Alembic comparison, pip-audit and the Docker build and health check all passed). NOT merged into `main`, NOT production-ready, no live Binance ingestion. (This replaces the earlier end-of-session status, which said nothing was committed or CI-verified.)**
- *Implemented and locally tested (offline, fake layers, throwaway SQLite):* `Retry-After: 0` fix and the shared `RetryAfter` classification (S1b, S4b); `RequestGate`, `RestrictionKind`, `GateOutcome`, `ProviderGateUnavailable`, `request_sent` (S2); the pure policy, saturation at `MAX_STRIKES`, provider identity, `authorize_request` (S3, S5b, S6a); `Transport` gate wiring: check before every attempt, record before raising, no in-call 429 retry, latch on a recording failure (S4); migration 0004 and `ProviderStateRow` (S5); the retired probe; the call-deadline send-by guard; `PostgresRequestGate.finish_status`.
- *PostgreSQL-verified in CI (run #19):* `provider_gate.py` with its real-database tests, migrations 0004 and 0005, and the S7 clearance tests all executed on PostgreSQL 16.16 with zero skips. Two earlier first-run failures (run #17) were a bug in a test helper (`sql()` called `.all()` on non-row statements), fixed in `a3eb92f`; the gate itself needed no change. Limit: CI runs with `-q`, so individual PostgreSQL test names are not in the log; execution is inferred from totals and zero skips.
- *Explicitly disabled:* any transport that can reach the network (refused with or without a gate), the Binance probe, live ingestion, workers, schedulers.
- *Not implemented (classified in the S8 section below):* the real-network trust rule (S6 follow-up), a structured `finish` result in the `RequestGate` protocol (today `PostgresRequestGate.finish_status` on the concrete class), an upper-bound CHECK for `strikes`, a process-wide block after an unknown commit.
- *Send-by guard:* the existing call-deadline check in `Transport._fetch` is the guard (a send is refused once the deadline has passed on the injected monotonic clock; the marker lives `deadline_s + 30 s`, so the gate must be built with the transport's `deadline_s`). A separate guard measured from the gate check was tried and removed: it can never fire before the deadline check does. It is best effort, not fencing: a suspended process, a clock that stops while suspended, or a mismatched `deadline_s` defeats it.
- *Unavoidable crash windows:* a crash after a reply and before `record` commits loses that restriction; a failed `record` leaves the old marker in place, so a new session waits one marker lifetime and then proceeds without knowing; a new `Transport` has a fresh latch, which is not recovery; a restored older database rewinds restrictions.

**D-020 S7 (manual clearance): implemented, committed in `c9bf294`, and CI-verified on PostgreSQL 16 in run #19 (see the S8 section).** `tradeplat/market_data/provider_clearance.py` (`clear_manual_block_audited`) and `scripts/clear_provider_block.py` (`python -m scripts.clear_provider_block`; exit 2 refused, 3 commit outcome unknown, 4 database failure) lift `manual_block` only, in one short PostgreSQL transaction with the gate's own locking, timeouts and database clock. Ban, cooldown, strikes, history and the marker are stored back unchanged, so an active ban or cooldown keeps blocking. Required: exact provider `binance_spot`, an operator, a written reason, and the exact confirmation `CLEAR binance_spot`; no force option, no automatic or time-based clearance, SQLite refused, no network access. The change and its audit row (migration 0005, table `provider_state_audit`) commit atomically; an audit failure rolls the clearance back; an unknown COMMIT outcome is reported and never retried. **The audit is application-enforced, not tamper-proof** (no append-only trigger; documented shortcut). **Reviewed exception:** `provider_clearance.py` is the only module besides `provider_gate.py` allowed to import the gate's private helpers (`_short_txn`, `_load`, `_store`, `_db_now`); a test enforces the allowlist. No real-network transport is enabled.


**D-020 S8: final acceptance review (2026-12-09).** Evidence: GitHub Actions run #19 on `c9bf294` (1704 passed, 0 failed, 0 skipped; ruff, mypy, Alembic comparison, pip-audit, Docker job all green). The branch is NOT merged and NOT production-ready.

*Pytest warnings in run #19 (8, three distinct), none suppressed:* (1) one `StarletteDeprecationWarning` (`httpx` test client): third-party deprecation, known since the foundation milestone, harmless, watch upstream. (2) four `SAWarning: transaction already deassociated from connection` at `tests/test_lease.py:272`, and (3) three at `tradeplat/market_data/lease.py:104`: raised by the 2.3b lease boundary tests that deliberately commit or roll back on the raw connection to prove the escape is detected; the lease code is unchanged by this branch and predates it. Technical debt, not a safety blocker; the smallest fix would be to assert the warning with `pytest.warns` in those tests, deferred so the lease tests are not edited in this milestone.

*Safety invariants, each backed by source and offline tests:* real-network transports refused with or without a gate (`Transport.__init__`; `test_provider_gate_transport.py`, `test_provider_safety_audit.py`); the probe has no network path (`scripts/binance_probe.py`, two tests); the gate is checked before every attempt and a refusal is proven unsent; 429/418/451 are recorded before the exception and 429 is not retried in-call; an unknown outcome never clears the marker; ownership plus epoch stop a stale session from clearing another's marker; database failures fail closed; a missing row is never created; manual blocks are cleared only by the audited command, which leaves ban, cooldown and strikes alone and commits with its audit row; the lease code and migration 0004 are unchanged; no scheduler, worker, trading or 2.3e code was added. The PostgreSQL parts are test-backed in CI, not observed against a live provider.

*Classification of the remaining D-020 items (an engineering assessment for review):*

| Item | Class | Why |
|---|---|---|
| Real-network trust rule | C deferred | Real-network transports stay refused, so it blocks 2.3e and any live polling, not this offline milestone |
| Send-by permission lifetime | B accepted | The call-deadline check is best effort, not fencing; documented |
| Structured `finish` result | C deferred | `finish_status` on the concrete class covers current use |
| Process-wide block after an unknown commit | B accepted | Enforced per session; a new session is blocked by the live marker |
| Strike upper-bound CHECK | C deferred | The policy saturates at `MAX_STRIKES` and refuses out-of-range input |
| Backup/restore rewinds restrictions | B accepted | Operational: restoring a database copy must be followed by a manual review of `provider_state` (to be added to the M10 backup procedure) |
| Non-atomic database check and HTTP send | B accepted | Inherent; documented |
| Application-enforced audit | B accepted | No append-only trigger; documented in 0005 |
| Provider behaviour not observed live | B accepted | Nothing here has called Binance; must be re-checked before any live use |

No item is classified A (completion blocker) for the offline provider-state milestone. Items classed C must be revisited before any real-network work.

*S8 clarifications (reviewer request).* (1) **Completing Phase 2.3 does not authorize live provider access.** Real-network transports stay refused by construction; before any real network access can be enabled, the gate's real-network trust rule and its permission-lifetime behaviour must be designed, implemented, tested and reviewed. (2) **Deviation from the original D-020 wording:** section A above says an unknown commit outcome blocks further requests in the *process* until a fresh read of the row succeeds. The implementation blocks per gate *session* (the dead session cannot be reused; a new session is held back by the still-live marker for one marker lifetime). This is an explicitly accepted limitation (class B), not full compliance with the process-wide rule.


---

## D-021: Milestone 3 quantitative analytics, local implementation (2026-12-10)

**Status update (2026-12-10): D-021 is merged into `main`** (`7723f71` and `665f058` are on `origin/main`). The words "working tree only", "untracked" and "not merged" below are historical and superseded. Milestone 3 was merged into main at 665f058b861a5bfec0ba7137002133edc711d76b. GitHub Actions run #23 on main completed successfully.

**Status (reconciled in M3.11): the roadmap and CLAUDE.md Part 6 scope is implemented in the working tree only (untracked, nothing committed), offline tests pass locally, NOT CI-verified, NOT merged. M3 is not declared complete until it is committed, merged and CI-verified.** M2 is not complete either (D-019/D-020 status is unchanged). No database, migration, network, trading or dependency change; `tradeplat/analytics/` imports no database, HTTP, socket, time or clock module (a test scans every file in the package).

**Boundary (`series.py`).** `build_series(candles, as_of_ms, settle_ms=2000)` is the only way in. It rejects, never repairs: empty input, a missing or non-integer `as_of_ms` (the caller passes the trusted exchange time; analytics never read a clock), mixed exchange/symbol/timeframe, duplicate, unsorted or off-grid open times, candles failing `candle_problems`, any candle not CLOSED at `as_of_ms` (FORMING or FUTURE, per D-014), values that do not convert to a finite float, and gaps (`GapInSeries`; `contiguous_tail()` is the explicit opt-in and reports what it dropped). Each bar carries `available_at_ms = open + duration + settle`.

**Float versus Decimal.** Candles stay `Decimal` (D-015). The single conversion to `float64` happens in `series.py`; analytics outputs are research numbers, never money, and must not feed accounting. `float64` has about 15.9 significant digits against up to 38 stored; accepted.

**Warm-up and formulas** (all on the close unless stated; `None`, never NaN or zero, before the first valid index; output length equals input length; the conventions are fixed here so M4 cannot silently substitute others):

| Output | Rule | First valid index |
|---|---|---|
| SMA(n) | `math.fsum` of the last n closes / n | n-1 |
| EMA(n) | alpha = 2/(n+1); seed = SMA of the first n closes; then alpha*x + (1-alpha)*prev | n-1 |
| RSI(14), Wilder | changes from index 1; first averages = simple means of the first n gains and losses; then (prev*(n-1)+x)/n; RSI = 100*g/(g+l); no movement = 50, no loss = 100, no gain = 0 | n |
| ATR(14), Wilder | TR = max(H-L, abs(H-prevC), abs(L-prevC)) from index 1; first ATR = mean of TR_1..TR_n; then Wilder smoothing | n |
| MACD(12,26,9) | line = EMA12 - EMA26; signal = SMA-seeded EMA9 over the valid line values; histogram = line - signal; requires fast < slow | line 25; signal and histogram 33 |
| Bollinger(20, 2) | middle = SMA; population standard deviation (divide by n), two passes around the fsum mean; bands = middle +/- k*sd; k finite and >= 0 | n-1 |
| Volume SMA(20) | base-asset volume, current bar included | n-1 |
| Relative volume(20) | volume / mean of the PREVIOUS n volumes; zero baseline = None, never infinity; zero volume is valid | n |
| ATR%(14) | 100*ATR/close; a non-positive close is refused | 14 |
| Historical volatility(20) | sample standard deviation (n-1) of log returns; n >= 2; optional annualisation by sqrt(365*24*3600000/duration_ms) (crypto trades 24/7) | n |
| Volatility regime | ATR% now / median of the previous 20 valid ATR% values (current excluded): < 0.75 CONTRACTION, > 1.5 EXPANSION, else NORMAL (bounds inclusive in NORMAL); UNDEFINED while the baseline is missing or zero | atr_period + baseline_period |
| ADX(14), Wilder (`indicators/adx.py`) | TR from index 1; +DM = up if up > down and up > 0 else 0 (-DM mirrored); the first smoothed TR/+DM/-DM (index n) is the SUM of the first n values, then S = S - S/n + x; +DI/-DI = 100*S_dm/S_tr; DX = 100*abs(+DI - -DI)/(+DI + -DI); first ADX = mean of the first n DX values, then (prev*(n-1) + DX)/n; zero smoothed TR gives DI 0 and a zero DI sum gives DX 0 (neutral). Other libraries seed differently; this is the original Wilder convention | +DI/-DI n; ADX 2n-1 (27) |
| VWAP (`indicators/vwap.py`) | typical price (H+L+C)/3 weighted by base volume, SESSION VWAP reset at every UTC day (open_time_ms // 86,400,000), accumulated left to right; zero cumulative volume = None (a later candle in the same day recovers); never a rolling window; for 1d and 1w candles every candle is its own session (its typical price) | 0 (None while the day's volume is 0) |
| OBV (`indicators/obv.py`) | first value 0; close up adds the volume, close down subtracts it, equal close leaves it unchanged; running sum. The LEVEL depends on where the supplied series starts: only comparisons inside one series are meaningful, never levels across independently truncated histories | 0 (none) |
| Stochastic RSI (14,14,3,3) | raw = 100*(RSI - min)/(max - min) over the last 14 RSI values (current included), zero range = 50 (neutral); K = mean of the last 3 raw; D = mean of the last 3 K; Wilder RSI as above | raw 27, K 29, D 31 |
| CCI(20) | tp = (H+L+C)/3; (tp - SMA(tp)) / (0.015 * mean absolute deviation from the window mean); a window of exactly equal typical prices = 0 | n-1 |
| Donchian(20) | upper = highest high, lower = lowest low of the last n candles INCLUDING the current one, middle = their mean. Descriptive only: any breakout logic built on it must use the PRIOR candle's channel | n-1 |
| Volume spike (20, 2.0) | relative volume >= 2.0 (equality counts); no ratio (warm-up or zero baseline) = no spike; threshold finite and positive | n |
| OBV trend (20) | OBV[t] against OBV[t-n]: UP, DOWN, FLAT (exactly equal), UNDEFINED before index n | n |
| VWAP deviation | 100*(close - VWAP)/VWAP with the session VWAP; None where VWAP is None or 0 | 0 |

The thresholds (0.75, 1.5, 0.5 x ATR zone tolerance, 5-bar breakout horizon) are provisional research defaults, not trading advice. Sums use `math.fsum` or a fixed sequential order so a prefix of a series gives bit-identical values.

**Look-ahead invariants (each tested).** (I1) the value at bar t, and every event emitted for bar t, is bit-identical whether or not later bars exist (prefix invariance, at many prefix lengths, for every output); (I2) replacing every bar after k with extreme values leaves everything knowable by bar k unchanged; (I3) a forming or future candle makes the boundary raise; (I4) a pivot is published only when its right window has closed and is never changed afterwards; (I5) a higher-timeframe value is used only if its availability time is <= the lower row's; (I6) the equality case works for 5m/1h, 1h/1d and 1d/1w and for settle margins 0, 2 s, 60 s and longer than a lower candle.

**Fingerprint semantics.** `Series.fingerprint` is SHA-256 over a fixed text form (version `analytics-series-v2`, identity, timeframe, and for every bar the open time and the canonical text of open, high, low, close, volume, quote volume, trade count and the provider close time; a missing optional value is written `~`, never equal to zero). It excludes `fetched_at` and `source`. A corrected candle (D-015) therefore changes it. **It is a DATASET fingerprint over the whole series passed in, not point-in-time provenance:** the same value is stamped on every row, including rows that precede some of the bars it covers, so it must never be read as proof of what was knowable at an earlier row. Causal correctness comes from each row's own `available_at_ms` and from the tests above. `as_of_ms` is not part of it.

**Market structure (`structure.py`; descriptive, no signals).** *Pivots:* swing high = high strictly greater than the `left` (2) highs before and >= the `right` (2) after (so the earlier of two equal extremes wins); lows mirrored. A pivot records its own candle and `confirmed_at_ms` = availability of bar index+right; pivots are listed in confirmation order. *Trend at bar t* (pivots confirmed by t only): UP = last two highs and last two lows rising; DOWN = both falling; RANGE = two of each but neither (equal is neither rising nor falling); UNDEFINED otherwise. *Zones:* an append-only event log; a zone's level is its first pivot's price and never changes; a pivot confirmed at bar c joins the nearest same-kind zone within 0.5 x ATR(14)[c] of the level (ties: oldest zone) or opens a new one; touch count = pivots joined; a pivot confirmed during ATR warm-up creates no zone event. *BOS / CHoCH:* on closes, strict comparisons; the level is the newest pivot of each kind confirmed before the bar; the trend is the trend as of the previous bar; with the trend = BOS (consumes its level), against it = CHoCH; nothing in RANGE/UNDEFINED; at most one CHoCH per direction per trend episode (an episode starts when the trend value enters UP/DOWN and ends when it changes). *Breakouts:* boundary = zone level +/- the tolerance of the latest zone event known before the candle; a zone must be armed (a close inside it seen; a new zone is judged on its confirmation bar's close) before a close strictly beyond the boundary is a BREAKOUT (PENDING, boundary frozen); within the next 5 bars the first close back inside (equality counts as inside) appends FAILED and re-arms at once, otherwise CONFIRMED_CONTINUATION is appended at bar b+5 and the zone re-arms after a later close inside; one terminal event per breakout; nothing is edited or deleted; no new breakout on a zone while one is pending. The arming rule was added by the implementation and accepted at review. *Labels (M3.10, `structure_labels`):* each confirmed pivot is compared with the previous confirmed pivot of the SAME kind, by exact float comparison with no tolerance: highs HH / LH / EH, lows HL / LL / EL; the first pivot of each kind is a baseline with no label; a label exists from its own pivot's confirmation time, in confirmation order, never relabelled. It is built on `find_pivots`, and `trend()` is consistent with it (UP = latest labels HH and HL, DOWN = LH and LL, anything else with both kinds labelled = RANGE; checked on random data). *Confirmed volume divergence (M3.9, `divergence_events`):* over consecutive confirmed pivots of the same kind: bearish = the second high is strictly higher but OBV at that pivot candle is strictly lower; bullish = the second low is strictly lower but OBV is strictly higher; equality of price or OBV is no divergence; the event is available from the second pivot's confirmation time, append-only, descriptive, never a signal.

**Multi-timeframe alignment (`mtf.py`).** `align(lower, higher, values)` gives each lower row the one higher-timeframe candle that opened at `latest_closed_open_ms(higher timeframe, row availability, settle)`, i.e. the newest higher candle whose availability is <= the row's (equality allowed; both series must use the same settle margin). Never interpolated, never carried forward. Reasons: OK, WARMUP, MISSING_HTF (the candle that should be visible is not in the higher series, never an older value), NOT_YET_AVAILABLE. Rows carry the lower and higher timestamps and both fingerprints.

**Scope coverage (M3.11 reconciliation).** Every item of the roadmap M3 task list and CLAUDE.md Part 6 has an implementation and tests: SMA, EMA, RSI, MACD, Bollinger, ATR, ADX, VWAP, OBV, Stochastic RSI, CCI, Donchian; volume SMA, relative volume, spikes, divergence, OBV trend, VWAP deviation; ATR%, historical volatility, expansion/contraction regime; pivots, trend, HH/HL/LH/LL (+ equal) labels, support/resistance zones, BOS, CHoCH, breakouts and failed breakouts; multi-timeframe alignment. **Deferred by design: alignment of non-float outputs (regime, trend, labels, zone/structure/breakout/divergence events) to a lower timeframe**; only `IndicatorSeries` values are aligned. This is an accepted limitation, planned for M4 integration; it narrows what the MTF acceptance covers and does not remove the rule that every analysis records its source timeframe and candle time (every output carries them).

**Known limitations.** A `Series` cannot hold a gap, so a missing higher-timeframe candle appears only as the higher series starting late or ending early (MISSING_HTF), and `contiguous_tail` removals are not distinguishable from candles never supplied. Reference values are hand-worked cases and independent exact-arithmetic (`Fraction`, `statistics`) references written in the tests; no published table is cited (the RSI first value on one commonly quoted 20-close example, 70.53, was reproduced during the audit from remembered data, which is not a citation). All tests use synthetic data; nothing was run on real exchange candles. SMA/Bollinger are O(n x period), zone matching O(pivots x zones) and the breakout scan O(n x zones): 20,000 hourly bars take about 1 s for the breakout scan and well under 0.2 s for everything else; fine for now, revisit before long histories or many symbols. On random-walk data the breakout stream is dense (about 7,200 events for 5,000 bars) because tolerance bands are narrow; M4 must filter, this module only describes. Callers must pass an exchange time that comes from the trusted clock; analytics cannot check that. OBV levels depend on the first supplied candle (see the table). `divergence_events` only compares consecutive same-kind pivots (no hidden or multi-pivot divergence). Defaults (spike 2.0, OBV period 20, Stochastic RSI 14/14/3/3, CCI constant 0.015) are provisional research defaults. Real exchange data was never used, so behaviour on gappy or odd real candles is unverified, and the M2 data-quality items stay open.

**Test evidence (local, 2026-12-10, Windows, Python 3.14, offline):** `tests/test_analytics_foundation.py`, `_indicators.py`, `_more_indicators.py`, `_volume_volatility.py`, `_structure.py`, `_mtf.py`: 227 tests; full offline suite 1631 passed, 300 skipped (PostgreSQL-gated); `ruff check .` clean; `mypy` strict clean (63 files); `git diff --check` clean. Mutation spot checks (temporary, reverted) confirmed that the tie-break, strict-close, episode, horizon, availability-equality, settle-margin, ADX seeding, VWAP reset, OBV equal-close, CCI zero-deviation, Donchian current-candle, Stochastic RSI zero-range, spike equality, divergence equality and timing, and label equality rules are each caught by a test. Not yet run in GitHub Actions.

## D-022: deterministic research strategies and signal persistence, Milestone 4 (2026-12-10)

**Status.** Implemented on `feature/m4-strategy-analysis`. **CI-verified at `98ae282`** (GitHub Actions run #24: PostgreSQL 16, 2427 passed, 0 skipped; ruff, mypy, Alembic comparison, pip-audit, Docker build and health check green). **Committed and CI-verified on the feature branch:** the Signal risk/reward consistency fix and the move of two helpers to `strategies/numeric.py` (`559ba72`), and this documentation (`9483e1d`): GitHub Actions run #25 on `9483e1d` passed both jobs (its exact pytest total was not read; locally 2125 passed, 312 PostgreSQL-gated tests skipped; ruff and mypy clean; the new check was not mutation-tested). Not merged into `main`, not production-ready.

**A. Scope.** Four long-only research baselines (trend following, mean reversion, breakout, momentum) on spot. They are research baselines, not validated or profitable strategies, and have no authority to trade. SHORT and NEUTRAL signals are deferred (spot long-only; "no signal" is a `NoSignal` result). Confidence is not calibrated against outcomes: that needs backtesting (M6).

**B. Architecture.** `BaseStrategy` is a protocol (`evaluate`, `validate_config`, `calculate_position_parameters`, `get_metadata`), with an explicit registry and versioned, validated, frozen configs. `tradeplat/strategies/` is pure: a test bans database, clock, network and environment imports; the database repository lives in `tradeplat/signals/`. `signal_id` is a hash of the logical decision (strategy, version, config hash, exchange, symbol, timeframe, decision candle, direction, optional logical key); `content_fingerprint` hashes the content, so a corrected input gives the same id and a different fingerprint. **The config hash includes the Python class name** (`type(self).__name__`): renaming a config class changes every signal id. This is an accepted convention, not a defect.

**C. Point-in-time correctness.** Only closed candles are used. The trusted `as_of_ms` is passed in; nothing reads a clock. Every observation carries its availability time and a signal is refused if any evidence is newer than its decision time. Higher-timeframe values come from the newest closed higher candle at the lower row's availability (plus the settle margin); a missing higher candle is never replaced by an older one. Structure pivots and zone events are used only after they are confirmed. Tests cover prefix invariance and future poisoning at the context, strategy, MTF and lifecycle levels. **Dataset and series fingerprints are provenance, not time authorization**: availability comes from `as_of` and per-observation times.

**D. Confluence.** Evidence is grouped by category; a category contributes at most its weight, however many correlated indicators agree (contribution = weight * supports / (supports + contradicts)). Neutral evidence counts for neither side. A missing category adds 0 and its weight is not redistributed; a missing required category means no score. **RANGE counts as supporting in momentum and breakout** (only DOWN is a refusal): a research convention, so a ranging market is not penalised for lacking a trend. The confidence value is labelled `UNCALIBRATED_RESEARCH_SCORE`; it is never a probability of profit. Weights and thresholds are provisional.

**E. Price integrity.** Levels are `Decimal`. The reference entry is the last closed price; stop = close - k * ATR; target = close + R * (close - stop); the strategies refuse a level set that does not satisfy these exactly. `Signal` enforces stop < entry zone <= first target with strictly rising targets, and (fix after run #24, `559ba72`) that the declared risk/reward is reachable from the zone: (T-H)/(H-S) <= R <= (T-L)/(L-S), both bounds inclusive, checked by exact `Decimal` cross-multiplication with the Inexact trap on (no division, float, rounding or repair). This is **zone consistency, not fill-price risk**. There is no tick-size rounding and no position sizing here; fill-price risk belongs to the paper execution layer, and the risk engine remains authoritative.

**F. Lifecycle.** Append-only events: ACCEPTED, REVISED, INVALIDATED, EXPIRED, SUPPRESSED_DUPLICATE, SUPPRESSED_COOLDOWN. Same id with different content is a revision; expiry stays anchored to first acceptance; A to B to A is legitimate (revision numbers differ, content may repeat); a revision with an older decision time than the current content is refused; terminal states never reopen; suppressions are audit-only; the lifecycle policy is versioned and hashed. Replay depends only on the visible prefix of the log.

**G. Persistence.** Migration 0006 adds six tables (`lifecycle_policies`, `signal_streams`, `signals`, `signal_revisions`, `signal_lifecycle_events`, `signal_policy_changes`) with NULL-safe CHECKs, unique operation keys, append-only triggers (SQLite abort; PostgreSQL functions plus TRUNCATE triggers) and a stream guard trigger. The payload is canonical JSON (`signal-payload-v1`) with a SHA-256. The repository is PostgreSQL-only, uses short READ COMMITTED transactions with set timeouts, takes `SELECT ... FOR UPDATE` on the stream row, then loads and verifies the whole log and fails closed with `CorruptHistory` on any malformed history or unknown schema version. Writes are idempotent through deterministic operation keys (a replay returns `replayed=True`; a mismatch is `OperationConflict`). An unknown COMMIT outcome is raised as `CommitOutcomeUnknown` and never retried; `reconcile` is read-only and answers FOUND, NOT_FOUND or INDETERMINATE. Downgrading 0006 is refused while signal rows exist unless `alembic -x confirm_erase_signal_history=yes` is given. Test fixtures that wipe a database run only after the throwaway-database URL validator accepted it.

**H. Accepted limitations.** Front truncation of the candle history changes a breakout logical key (tested limit). Config hashes depend on class names. `operation_id` is not stored, so operation keys cannot be fully recomputed from storage. A privileged database role can disable the triggers: the triggers are tamper evidence, not a security boundary. Confidence is uncalibrated; thresholds and weights are provisional; no real-market performance validation exists. CI tested thread concurrency and a simulated commit loss (an engine commit hook); a real connection loss during COMMIT and multi-process races were not tested.

**I. Boundaries.** Strategies and the signal repository create no orders, touch no balances, bypass no risk check, read no secrets and use no network. A signal is research output, not a risk approval. Real-network provider transports stay disabled (D-020). Nothing here authorises live trading.

## D-023: M5 paper-exchange persistence decisions delegated to the engineering side (2026-12-17)

**Status.** The product owner delegated these open decisions ("decide for me whatever decisions"). They are design decisions for the paper-only exchange; none enables live trading. Nothing is pushed or merged; no migration has been applied to any database.

1. **Operator authority.** A trading resume or an integrity-block clearance is an operator action by an identity on an allow-list configured by the deployment (`QUANT_OPERATOR_IDS`, comma separated; empty = nobody may resume). Authentication of that identity belongs to the API layer, not to the exchange library; the library only records the actor and refuses an actor that is not on the list. A resume record is bound to one verified `journal_seq` and one state fingerprint. Clearing an integrity block is a separate action with its own reason and is never implied by a resume or a load.
2. **Maximum mark age.** Reuse the existing risk-config data-age limit for prices (`max_data_age_seconds.price`, 60 s at the time of writing). A mark older than that cannot advance the high-water mark and a submission valued on it is refused.
3. **Numeric limits.** The current numeric policy (quote quantum 1e-8, max initial cash 1e9, max notional 1e9, max balance 1e12; storage NUMERIC(38,18)) is accepted as the real paper limits. They are part of the policy fingerprint, so a change is visible.
4. **High-water mark.** Advanced only by a committed submission today; the public `portfolio_snapshot()` becomes read-only and explicit valuation units are the only other way to advance it.
5. **Single writer.** One writer per exchange journal: a PostgreSQL advisory lock plus a `writer_epoch` compare-and-set in the head row (stale writers are refused).
6. **Checkpoints.** Accelerators only. One every 500 journal units; keep the last three plus the genesis. A checkpoint that does not match the journal is discarded.
7. **Migration order.** The M5 journal migration is revision `0008_paper_journal` chained after `0006`; M2's `0007` stays independent (no cross-table foreign keys), and the two heads are joined by an Alembic merge revision when both are on `main`.
8. **External anchoring.** None for the paper exchange (the head hash lives only in the database). Revisit before any non-paper use.

## D-024: Journal integration choices made while building M5 (2026-12-17)

Made under the owner delegation of D-023; local only.

1. **Genesis is not a new unit type.** The genesis identity is the chain predecessor of sequence 1; the initial deposit is ordinary ledger evidence in the `operator` unit keyed `genesis` at sequence 1.
2. **Per-fill evidence order** is fill, its ledger entry, its budget (budgets exist for entry fills only).
3. **Direct halt identity.** A halt unit is keyed by an explicit action id or `halt@<time>`; the shared text `direct_halt` is no longer the cancel cause.
4. **In-place rollback kept.** The exchange keeps its snapshot-and-undo rollback with the journal commit as the last step, rather than building state aside and swapping it.
5. **Valuation unit.** `record_valuation()` is the only way, apart from a submission, to move the peak; it is idempotent per action id.
6. **Operator actions** are bound to the journal head and a state fingerprint; the plain `resume()` is closed for a journaled exchange.
7. **Migration 0008 has append-only triggers** (entries, evidence, conflicts; a forward-only head row), written for SQLite and PostgreSQL, the PostgreSQL branch unrun; there is no PostgreSQL repository yet.
8. **SQL journal is a subclass of the in-memory one (J6).** All checks stay in `InMemoryJournal.commit`; `SqlJournal` adds one database transaction per accepted unit (head-row compare-and-set, then entry and evidence rows) and undoes the in-memory append if it fails. Epoch takeover and refusals are persisted; a stale writer is recorded as a conflict. SQLite tested only.

## D-025: Restart is read-only until the journal carries order definitions (2026-12-18)

Made under the owner delegation of D-023; local only.

A live, writing exchange cannot be rebuilt from today's journal: order price, tick and step sizes, expiry and the full risk decision are not stored (only the order events, fills, ledger entries and submission outcomes are). Rather than guess them, J7 adds **read-only** views (`paper/readmodel.py`) and the endpoints `GET /paper/orders`, `/paper/orders/{id}`, `/paper/trades`, `/paper/reconciliation` (operator token). A process restarted after a crash can show and reconcile history but cannot accept new entries. A later slice that enriches the evidence (order definitions, decision record) is needed before a writing rebuild. Endpoints have no `/api/v1` prefix, like the existing ones.

## D-026: A writing rebuild from the journal; submission evidence carries the full decision (2026-12-18)

Made under the owner delegation of D-023, at the owner's request ("do it now"); local only. Supersedes the limit in D-025.

The ORDER_CREATED event already holds the complete order definition (price, step, tick, expiry, reserved cash), so orders needed nothing new. The one missing piece was the risk decision, so the `submission` evidence record now also carries `RiskDecision.model_dump_json()` (a retry after a restart must return the same decision). The journal has never held real data (paper only, migration 0008 unapplied outside tests), so the record shape changed in place without a version bump.

`rebuild_exchange(journal, cfg, policy, participation=...)` (`paper/rebuild.py`) rebuilds from evidence only and returns the exchange only after: history loadable, independent projection equal to the rebuilt state, and `reconcile()` clean (report-level findings aside). Otherwise `RebuildError`, and no writer epoch is taken. A halt or integrity block stays in force until an operator act. The read-only API of D-025 stays as it is.

## D-027: Corrections from the M5 CI-readiness audit (2026-12-19)

Made under the owner delegation of D-023; owner asked "fix them".

1. **The operator allow-list is required.** `rebuild_exchange(..., allowed=)` has no default, and the read model and the `/paper` API read `QUANT_OPERATOR_IDS`. A resume or clearance by anyone else is a problem, never honored: the rebuild refuses and the reconciliation view reports it. An empty list authorizes nobody.
2. **Journal schema 2.** `GenesisIdentity.schema` is now 2, so a journal created before the submission record carried the decision (D-026) has another genesis identity and is refused with `genesis:identity_mismatch`. Unreadable evidence of any other format raises `RebuildError(["evidence:unreadable"])`, never a raw exception.
3. **Rebuild coverage.** Tests now rebuild an integrity block, its clearance and the resume, partial fills, a bar gap, an expiry and a numeric halt, and compare the full state and (for the partial fill) the continued hash chain.
4. **Migration heads** are gated in ROADMAP (merge revision required when 0007 and 0008 meet). Not resolvable here: 0007 is not in this branch.

## D-028: M6 backtesting decisions (2026-12-21)

1. **One execution path.** Backtests run through `PaperExchange`; the risk engine stays the only approver.
2. **Out-of-sample isolation.** Selection never reads test bars; sensitivity never runs them; Monte Carlo reads only finished test trades and feeds nothing back.
3. **Records are checksummed, not signed.** Monte Carlo trades are checked by rebuilding from the original source record (`verify_source`).
4. **Failures stay visible.** Refused, failed and incomplete runs are kept and classified. A failed candidate or grid variant does not by itself unverify a record; accounting or data-completeness findings do.
5. **Too few trades is a warning.** Such test folds stay in the walk-forward net-return summary, so low-activity folds cannot flatter it.
6. **Metrics version 3.** Adds gross return, exposure, turnover, win/loss averages, holding time, trade frequency and the buy-and-hold benchmark. Definitions of earlier metrics are unchanged; nothing was persisted under version 2.
7. **Known narrowing.** Only the trend-following strategy has an adapter; summaries across folds and grids aggregate a subset of the metrics (docs/BACKTESTING.md).

## D-029: Read endpoints refuse an unverified paper journal (2026-12-23)

M7 step 1. `/paper/orders`, `/paper/orders/{id}` and `/paper/trades` answered from a journal that failed chain or projection checks, with no warning (only `/paper/reconciliation` reported it). They now return **409** with the problem codes, and a journal that cannot be loaded is 409 instead of 500. `/paper/reconciliation` still answers for a damaged journal, because listing the problems is its job. Later M7 money endpoints use the same rule.

## D-030: Portfolio numbers come from a rebuild of a journal copy (2026-12-23)

M7 step 2a, calculation only (`paper/portfolio.py`), no endpoint yet. The journal is rebuilt on an in-memory copy with `rebuild_exchange`, so every existing replay and reconciliation check applies and the real writer epoch is never taken. A missing mark gives no valuation (never zero); a mark older than `max_data_age_seconds.price` gives `valuation: stale`. Exposure is gross (long-only) and concentration is the largest holding over equity, both rounded down to 6 places. Correlation is deferred: there is no price history. **Open:** the endpoint needs the journal's numeric policy and participation share, which have no production configuration yet (only tests define a policy).

## D-031: Portfolio and risk endpoints; paper settings file (2026-12-23)

M7 steps 2b and 3. `config/paper.toml` holds the numeric policy and the participation share (owner approved these values, the same ones the tests use). Numbers must be quoted strings; unknown keys and schema versions are refused. It is read once at startup. `GET /paper/portfolio` and `GET /paper/risk` need the operator token and answer: 503 missing or invalid settings, 409 a journal that fails any check or was written under other settings, 404 no journal. The file does not repeat the risk-config hash or policy fingerprint: the journal's genesis identity already binds both, and a second copy would have to be edited with every risk change. Percentages are rounded down; whether a limit is reached is decided on exact values. Exposure limits are judged on current holdings. Correlation here is only the static groups of `risk.toml`; price correlation stays deferred.

What is verified: every number and event under `/paper/portfolio` and `/paper/risk` comes from the one journal state named in `provenance`. `kill_switch` is the exception: it is current system state, read after the calculation and stamped `kill_switch_observed_at`.

_D-032 to D-035 were written on the M2 branch as D-023 to D-026 and renumbered when it was joined with `main`._


## D-032: M2 market-data completion, offline components (2026-12-10)

**Status.** Implemented on `feature/m2-market-data-completion` (not merged). Run #35 (d8e2ead): 3244 passed, 1 skipped. Run #36 (3b73cc0): 3266 passed, 1 skipped, 8 warnings; ruff, mypy, pip-audit green; the Docker job finished green. The one skip is the known concurrent-transaction test in `tests/test_freshness_repository.py`, which is not evidence that it ran. Runs #32 to #34 were also green; their exact totals are not recorded here. Runs #28 to #31 were not re-read for this record.

**A. Offline ingestion and backfill.** Ingestion, backfill and gap planning run only against scripted offline transports. Nothing fetches automatically and no worker or scheduler exists.

**B. Freshness is not completeness.** `/health` evaluates freshness per series and never scans history; `completeness.checked` is always false. Freshness needs a trusted exchange time; the default application supplies none, so every series is UNKNOWN (never read as healthy). A storage inconsistency forces UNKNOWN.

**C. Read-only API.** `/api/v1/candles` and `/api/v1/markets` read stored rows only, return exact decimal strings, and use exclusive keyset cursors. Pages carry no cross-request snapshot guarantee; only the markets page is read in one REPEATABLE READ transaction on PostgreSQL. A candle page reports gaps only inside itself. See docs/API.md.

**D. Metadata policy and fenced writers.** Symbol rules compare exactly (Decimal equality). Older `fetched_at` is STALE, equal with different content is AMBIGUOUS, newer is CHANGED; `fetched_at` is our own clock, so this ordering is best effort. Tickers are ordered only by `exchange_time_ms`. Writers take 1 to 20 records of one exchange without duplicates, run inside the lease guard (token checked before and after, commit refused inside, no retry), and refuse the whole batch on any INVALID or AMBIGUOUS row; STALE rows are skipped and counted. A CHANGED symbol rule is updated together with an `audit_log` row (actor `market_data`, action `market_symbol_rules_changed`) in the same transaction. Tickers keep only the latest snapshot; nothing is deleted. The Session-taking functions stay private because a test forbids public functions that hand out a Session.

**E. Ticker provenance.** A stored ticker's `bid`/`ask` are informational, not executable quotes, and its API freshness is always `NOT_EVALUATED`. Known consequence: a real exchange zero bid or ask would make that ticker INVALID under the current policy.

**F. Order-book parser is parser-only.** It accepts a recorded REST depth payload: strict shape, plain unsigned ASCII decimals, strictly sorted sides, no crossed or locked book, default depth 100, no truncation, status `REST_SNAPSHOT_ONLY`. The depth endpoint is not on the transport allowlist; nothing fetches or stores depth.

**G. Digit parsing.** Python's `\d` and `Decimal()` accept non-ASCII digits, so numeric patterns use `[0-9]`. Fixed in the Binance numeric parser (`d381372`) and the used-weight header (`3b73cc0`); the Retry-After classifier was already ASCII-only.

**H. Accepted limitations.** No PostgreSQL test for a lease lost during a metadata write or an unknown commit outcome (inherited from the guard). Nothing calls the writers. Query cost on a very large candles table is unverified. No real uvicorn run. CoinGecko, WebSocket recovery, the real-network trust rule, controlled live validation and final acceptance are open. No real-network access is enabled; no trading capability exists.

## D-033: offline CoinGecko asset metadata and transport isolation (2026-12-11)

**Status.** Implemented and CI-tested on `feature/m2-market-data-completion` (not merged), against synthetic fixtures and `httpx.MockTransport` only. NOT verified against the real CoinGecko API and not approved for production use. Evidence: C6a `5ca0326`, run #38; C6b-1 `8d5bcea`, run #39; C6b-2 `20301fc` and `16c8b18`, run #40; C6b-3 `ea1323f`, run #41 (3651 passed, 1 skipped, 8 warnings; ruff, mypy and pip-audit clean; the Docker job's result was taken from the run-level success, its log was not read).

**A. Purpose and authority.** Market-capitalisation and supply figures as informational research context. They are never authoritative for Binance prices, symbol rules, trading, sizing or risk.

**B. Mapping.** A reviewed table, BTC to `bitcoin` and ETH to `ethereum`, both PROVISIONAL. Unknown assets are refused: no ticker search, fuzzy matching or discovery.

**C. Parsing.** Frozen models. Raw bytes are parsed with `Decimal`; no binary float is created. Duplicate keys, NaN and Infinity, a wrong id or symbol echo, a missing requested asset and a provider time more than 5 minutes ahead of the observation time are refused.

**D. Fixtures.** Synthetic and labelled so. They prove the parser's rules, not compatibility with the provider.

**E. Adapter.** Its own interface, not the exchange `MarketDataProvider`: `asset_metadata` returns the items, `asset_metadata_with_warnings` returns items and supply warnings. Each call validates first and sends at most one request (plus the transport's bounded retries). The caller supplies the observation time.

**F. Shared transport.** One keyword-only `body_decoder` (default: the strict Binance parser) applies to HTTP 200 bodies only, after the size limit; error bodies keep the strict parser. Two CoinGecko key parameter names are now refused. In the same slice the declared Content-Length is read as ASCII digits only (non-ASCII digits are ignored; the streamed count is the limit). `make_transport` is unchanged.

**G. Isolation.** The factory accepts only `https` on a reserved `.test` or `.invalid` host, only paths under `/synthetic/`, and only `MockTransport`. It has no gate argument.

**H. Supply warnings** are returned as data and logged. Values are never repaired.

**I. Rate limits.** PROVISIONAL offline values (5 requests per minute, 2 retries, 20 s deadline, 1,000,000 byte cap). They are not CoinGecko's limits.

**J. Accepted limitations and deferred work.** The response shape, endpoint paths, parameter names (`synthetic_*`), terms, rate limits and credential needs are unverified. There is no production host or endpoint, provider-state row or gate, real-network trust rule, persistence or automatic fetching. A 429, 418 or 451 is remembered by one transport object in memory only. The shared transport classifies errors the Binance way, so a reply `{"code": -1121}` becomes `UnsupportedSymbol`; classification must become provider-aware before any real access. Separate Binance debt, unchanged: duplicate JSON keys resolve to the last value; a malformed 200 reports `request_sent` as unknown; one decimal number in an error body hides its code.

## D-034: notification-only stream recovery with REST-authoritative candle persistence (2026-12-11)

**Status.** Implemented and CI-tested on `feature/m2-market-data-completion` (not merged), offline only: no WebSocket client, connection, worker or scheduler exists. Evidence: commits `675157b` (parser and state machine), `35c95d3` (scripted integration and importer guard), `ade0a96` (PostgreSQL tests); GitHub Actions run #43 on `ade0a96`, run-level success. The pytest step read `3902 passed, 1 skipped, 8 warnings`; the one skip is the known `tests/test_freshness_repository.py:200` (needs real concurrent transactions). That equals the local count (3411 passed plus 492 skipped, minus that one) so every PostgreSQL variant ran; individual PostgreSQL test names were not listed. Ruff and `mypy` (102 files) steps passed. The Alembic comparison, dependency audit and Docker job steps were green; their output was not read. Provider message semantics are NOT verified against real Binance stream documentation.

**A. Architecture and authority.** A stream message is a doorbell, never a candle. It carries no prices to store and nothing is stored from it. The REST backfill (`run_backfill` through the lease-fenced writer) remains the ONLY candle writer. Exactly one module, `stream_integration.py`, may import the backfill executor (guarded in `tests/test_backfill.py` and `tests/test_stream_integration.py`).

**B. Message parsing.** `stream_messages.py` accepts raw text or bytes of at most 4096 bytes for one expected exchange, symbol and timeframe. It refuses invalid UTF-8, duplicate keys, floats, NaN and Infinity, nesting, wrong series, non-boolean closed flags, non-integer or out-of-range times, and open or close times off the timeframe grid (weeks on the Monday grid). The output is a frozen `KlineNotice` without prices. Field names (`e`, `E`, `s`, `k.t`, `k.T`, `k.s`, `k.i`, `k.x`) are PROVISIONAL. No kline sequence number is assumed.

**C. Finality and trusted time.** A forming notice, an exchange-reported closed notice, a candle eligible under trusted time and the settle margin, and a candle actually stored are four different things. A closed flag does not authorise storage. Event time is not trusted exchange time. The local wall clock is never a fallback. A future-dated notice cannot widen the recovery range, because the range comes only from a caller-supplied trusted instant (reduced by `MAX_ROUND_TRIP_MS`, then `target_range`). A refused trusted clock means no backfill call.

**D. Recovery state machine.** `stream_recovery.py` is pure: `step(config, state, event)` returns a new immutable state and actions. States DISCONNECTED, CONNECTING, SYNCING, LIVE, RESTRICTED, STOPPED. The versioned, hashed configuration has no defaults. At most one backfill is outstanding. Reconnects and unsuccessful reconciliations are bounded. RESTRICTED is sticky until an explicit clearance with a reference. Lease loss, unknown commit outcome, a stop request and an exhausted reconnect budget are terminal.

**E. Pending notices and reconnects.** A closed notice that arrives while a backfill runs is remembered; the earlier result cannot clear it, and a second backfill must verify the newer candle before LIVE. Duplicate and older notices are coalesced and never move the watermark back. A reconnect invalidates earlier verification. A far-future notice keeps the machine out of LIVE until trusted time reaches it (fails closed, an availability cost).

**F. Meaning of LIVE.** LIVE means only that the configured recovery window was verified complete in storage at the last reconciliation and nothing newer is pending. It does NOT mean complete history, an active real connection, observed real Binance behaviour, a reachable provider, or production readiness. The report carries the last verified window; older gaps stay visible in storage. `sync_state` is a high-water mark, not completeness proof.

**G. REST integration, leases and crashes.** A result is reported verified only from a real `BackfillOutcome`: status COMPLETE, the exact window and series, `remaining_missing == 0` (read from storage after the pass), zero deferred slots and a trusted instant. `clock_history.effective_ms` is a trusted instant, not proof of the re-read. Lease renewal around requests, no transaction across HTTP, `LeaseLost` and `CommitOutcomeUnknown` stopping the pass with no retry, and restart re-derivation from stored gaps are the existing backfill contract, unchanged. A restriction stops later requests and is never cleared automatically.

**H. CI evidence.** See Status. SQLite stand-in tests prove logic only; fencing and expiry behaviour is PostgreSQL evidence.

**I. Accepted limitations.** `verified_repaired` is `initial_missing - remaining_missing` from two separate snapshots, so another legitimate fenced writer filling slots in between is counted too; it is the observed reduction, not necessarily this pass's inserts. The final remaining-gap count is the completeness evidence. A lost notice is repaired only by the next closed notice or a reconnect. A window with no closed candle ends the pass with `NO_CLOSED_RANGE`. The scripted reconnect tests do not prove live WebSocket behaviour.

**J. Deferred.** A real WebSocket client and its dependency decision; a runtime supervisor or scheduler; a stream-specific provider-state permission (REST permission does not authorise a WebSocket); delivery of trusted time to a runtime; real stream semantics, limits and recovery behaviour; the real-network trust rule (M2-C8); controlled public-data validation (M2-C9); final acceptance and merge (M2-C10).


## D-035: database-backed capability authorization, request gate and scoped network session (M2-C8e and M2-C8f, 2026-12-14)

**Status.** C8e (authorization schema, contracts, repositories and the capability request gate): completed and CI-verified in the closing reviews recorded for it. C8f-A to C8f-C (factory foundation, binding seal, session state machine, mock-only scoped session) are implemented and CI-tested. C8f-D (PostgreSQL tests of the scoped session): committed and **run-level CI-green only**. C8f-E (this documentation): pending review. C8f-F (owner decisions): pending. C9 (controlled public-data validation): **not authorized**. C10 (merge to `main`): **not authorized**. M2 as a whole is **not complete and not merged**. The factory is disabled and the transport is `httpx.MockTransport`-only: no real request has been made and none is permitted by this decision.

**A. What is implemented, and what is only a future design.** Implemented: the pipeline `compiled policy -> authorization repositories -> capability request gate -> scoped network session -> Transport (MockTransport only)`. Future design, not implemented and not approved: a factory that could build a real session, a real transport, provider budgets and weights, operator authentication, restricted database roles, capability-aware manual-block clearance and any real-provider request.

**B. Authorization is database state, verified on every attempt.** A capability (`binance_rest_public`, `coingecko_rest_metadata`, `binance_ws_notify`) is permitted only if the database holds a deployment identity, a content-addressed policy snapshot and an unrevoked, unexpired authorization epoch that is the highest for that capability (migration 0007). The pure contract (`network_permission_contract.py`) returns evidence, never permission and never a token. The gate (`network_request_gate.py`) reads the facts again under the provider row lock **before every request attempt**; nothing is cached across attempts. The verifier names, in order, a wrong deployment, a revocation, an expiry, a not-yet-valid window and only then an active provider restriction. A revocation or a newer epoch is seen by the next attempt; there is no fallback from a revoked epoch to an older one.

**C. Capability to provider row.** Each capability maps to one `provider_state` row (`binance_rest_public` uses the existing `binance_spot` row; migration 0007 adds `coingecko_rest_metadata` and `binance_ws_notify` in the safe default state). The legacy gate keeps its own check and shares the marker columns of the `binance_spot` row; `ALLOWED_PROVIDERS` is unchanged. REST permission never authorizes a WebSocket.

**D. The marker is liveness, not permission.** A successful check writes a holder id and an epoch into the capability's row, with an expiry from the **database clock** (the client deadline plus a margin; 30 s margin in the current code, an inherited value, not an approved operational limit). It keeps a second process from sending at the same time. It does not grant anything: permission is re-verified on each attempt. A holder whose marker expired or was taken over gets `SessionLost`, its gate ends for good and it never renews. Epochs only increase. **Restart and abandoned-session recovery:** A process restart does not release an existing in-flight marker. A new session is refused while the previous marker remains live. After database-clock expiry, a new holder may acquire the marker with an incremented epoch. The abandoned holder cannot renew or release the new holder's marker and will encounter `SessionLost` if it resumes and checks again. Recovery therefore depends on marker expiry, not an automatic cleanup process.

**E. Restriction recording.** An observed 429, 418 or 451 is saved **before** the typed error is raised (`RateLimited`, `ProviderBanned`, `GeoRestricted`; these are siblings of the gate-unavailable errors, never the same class). A record needs no marker and no valid authorization, so a restriction seen after a revocation or a takeover is still kept. A 429 or 418 counts one strike per episode and never shortens an existing wait; a 451 sets a manual block and adds no strike. A restriction is checked before the marker. The HTTP client also remembers a 418 ban **in process memory** and refuses the next request before it asks the gate (tested). Nothing clears a restriction automatically; manual clearance is still the legacy audited command and is not capability-aware (F1, open).

**F. Unknown commit outcomes are never retried.** If a check commit may or may not have been saved, nothing is sent (`request_sent` False), the gate ends and is marked broken and the session cannot be reused. If a record commit is uncertain, the caller gets `ProviderGateUnavailable` with `request_sent` True and the session is broken. If a finish fails, the status is `FAILED`, the marker is left to expire and the failure never replaces the request's own error.

**G. Scoped session and cleanup.** `network_session.py` wraps one gate and one transport. Phases: NEW, ACTIVE, CLOSING, CLOSED, BROKEN (pure state machine in `network_session_state.py`). One request at a time (`SessionBusy`). `close()` never waits: idle, it cleans up now; during a request the **request thread** cleans up when it ends, and a normal result is withheld (`SessionEndedDuringRequest`) while a typed error from the request still propagates. Cleanup order is: record (already done), client close, then `gate.finish`, once. A cleanup failure on the request path is logged by class name only and never replaces the request error; on a direct `close()` it is raised once. The finish status distinguishes RELEASED, NOT_OWNED, KEPT_UNKNOWN, SKIPPED_BROKEN and FAILED and never claims a release it did not verify. The only builder is `_open_mock_session`, which accepts only a `MockTransport`; no production code calls it.

**H. Interim accounting (a known limitation).** The transport does not yet report whether a successful call was delivered, so every response that comes back proposes `UNKNOWN` at cleanup. A clean success therefore keeps its marker until it expires (deadline plus margin, 60 s in the tested configuration) and a second session on the same capability is refused for that time. This costs availability, not safety. A later change must make the transport report delivery history before any real-network activation.

**I. Factory default-deny.** `network_factory.py` can validate a configuration and nothing more. `open_real_session()` takes nothing, reads nothing and always raises `RealNetworkRefused`. No flag, environment variable or argument can enable it, the configuration type has no field for a transport, gate, URL, engine or credential, and the HTTP client refuses every transport that is not a `MockTransport` whether or not a binding seal is present. Known shortcut: a `MockTransport` subclass is trusted test code, not a sandbox.

**J. What is not guaranteed.** The database lock does not make an authorization check and the HTTP send atomic: a process suspended after a successful check can resume and send after it lost ownership. Restoring an older database copy rewinds authorization epochs, revocations, deployment generations, restrictions and markers; a deployment identity is an identity check, not a secret and not monotonic restore protection. The append-only triggers are tamper evidence, not a defence against a privileged database role. Anyone holding the database URL can still write these tables directly: there are no restricted database roles and no operator authentication, and no CLI, API route or script calls the activation or revocation repositories. Exchange-supplied error text is untrusted; it is redacted and cut to 120 characters, but a logging handler that prints exception messages could still show it.

**K. Evidence (read this before relying on it).** VERIFIED (exact Pytest line read from the raw failing job log): run #73 on `b5a850d` `2 failed, 5243 passed, 1 skipped`; run #75 on `3cc1694` `1 failed, 5273 passed, 1 skipped`; run `49168746529` on `40b2b81` `1 failed, 5297 passed, 1 skipped, 8 warnings`. Each failure was a wrong expectation in a new test (a manual block adds no strike; a retained marker blocking a second session; the wrong refusal class; the in-process 418 ban), fixed by a test-only corrective commit; no production defect was found. RUN-LEVEL GREEN, SUMMARY UNREAD: `ea83853`, `461a15b`, `7b1f450`, `e678480` (run `49165783405`), `dd0ca5d` (run `49170127523`) and `4bfa056` (run `49172356706`); the GitHub log viewer marks those steps as truncated and the Pytest line was not read, so **no passed-count is claimed for them** (any projected total is a projection, not evidence). Local counts: 4494 passed, 814 skipped offline at `4bfa056` (the PostgreSQL tests skip without a database). PostgreSQL behaviour of the scoped session is proven only by those green runs.

**L. Deferred and open.** Successful-call delivery history; provider budget units and endpoint weights; the marker margin and deadline ceiling as approved limits; restricted database roles; operator authentication; deployment identity provisioning; restore protection and external monotonic evidence; capability-aware manual-block clearance (F1); CoinGecko production endpoints and terms; a WebSocket runtime; C9 scope; and every real-network step (C9, C10 and any later activation need separate explicit owner authorization).

## D-036: M2 branch joined with main (2026-12-23)

`feature/m2-market-data-completion` and `main` were merged on `integrate/m2-with-main`. Revisions 0007 and 0008 both follow 0006 and share no table; `0009` joins them without renumbering. The M2 decisions D-023..D-026 became D-032..D-035. On SQLite (no transactional DDL) a downgrade that 0007 refuses can leave the merge step, or an empty paper journal, already undone; `alembic upgrade head` restores it. Joining the code enables nothing: real network transports are still refused.

## D-037: /health never calls a series with a recent hole FRESH (2026-12-23)

Amends the M2 rule that freshness ignores holes. Among the last 500 candles up to the newest one, any missing slot turns FRESH into UNKNOWN (`RECENT_GAPS`); older history is still not measured.

## D-038: the HTTP client may build a real transport, only behind the capability gate (2026-12-24)

The owner allowed Binance **public** market data for M2 (read-only, no credentials, no trading), after the safety code is built and passes its tests. First step: `Transport` builds its own HTTPS transport when none is passed in **and** a binding seal minted for that exact `CapabilityRequestGate` (PostgreSQL only) matches host, endpoints, policy hash and HTTP policy. A caller-supplied non-mock transport is still refused, and no flag or environment variable exists.

`network_binance.open_binance_session()` builds that session for one compiled policy (data-api.binance.vision, four public market-data paths, 1,200 weight per minute, 24 h authorization at most). Nothing in the application calls it yet; the old `open_real_session()` stub still refuses. Still to build before any request: operator provisioning of identity, policy and activation, and a runner. Accounting stays as in D-035 H (a clean success keeps its marker until it expires; an availability cost only, so a run uses one session).

**On/off commands.** `python -m tradeplat.market_data.network_cli status|allow|revoke` provisions this installation's identity (kept in the ignored file `deployment_id.local`, outside the database), registers the compiled policy and activates or revokes one authorization of at most 24 hours. `allow` and `revoke` need a reason and an explicit `--confirm`.

**Download runner.** `python -m tradeplat.market_data.download --days N` (1..11, default 7) fills BTCUSDT and ETHUSDT on all eight timeframes through the gated session and the existing fenced backfill, one pass under the worker lease. Only missing candles are requested, so a rerun repairs gaps. It does not repeat by itself.

**First real run (2026-12-24, PostgreSQL 19 on the owner's computer).** Access allowed for this run, then revoked. `download --days 7`: all 16 series COMPLETE, 26,748 rows, no duplicate keys, no OHLC or volume violations, no recorded issue and no provider restriction. A rerun about a minute later stored only the newly closed 1m and 5m candles. CI and this project's tests use PostgreSQL 16; the run used 19.

## D-039: trusted time for /health comes from the last measurement, in a local file (2026-12-25)

The process that talks to Binance (today the download) saves the clock offset it measured to `clock_offset.local` (ignored by git). The served API reads it as its trusted-time supplier; `/health` still contacts nothing and writes nothing. The existing closure rules decide trust, so after 10 minutes without a new measurement, or if this computer's clock moves backwards while the API runs, every series is UNKNOWN again. There is no local-clock fallback.

Limits: a clock moved backwards across an API restart, or a clock stepped by hand within the 10 minutes, is not detected. A file instead of a table, so no migration; an API in a container does not see a file written outside it.

## D-040: the live notification stream (2026-12-25)

`python -m tradeplat.market_data.live` keeps BTCUSDT and ETHUSDT candles current from Binance's public combined kline stream (`wss://data-stream.binance.vision/stream`, 16 series). It reuses the D-034 state machine: a "closed" message only asks the fenced REST backfill to run, and every (re)connection reconciles all series. One new dependency: `websockets`.

**Permission.** A separate capability (`binance_ws_notify`) with its own compiled policy, switched on by `network_cli allow --stream`; REST permission never authorizes it. The capability gate is asked before every dial and every 10 s while connected, so a revocation disconnects within about 10 s. No redirects, no proxy, messages over 4,096 bytes refused. A 429/418/451 handshake is recorded as a restriction.

**Stops instead of guessing.** A lost permission, a REST restriction, a lost lease, an unknown commit, an untrusted clock at start or ten failed reconnections end the process; it does not restart itself. After a crash, the REST marker can refuse a new start for up to a minute.

**Limits.** One thread: during a long catch-up, messages wait in the client's buffer. A computer asleep for over a minute ends the run. Offline tests use a scripted connection, so real reconnect behaviour is only as verified as the real runs recorded here.

**First real run (2026-12-25, PostgreSQL 19).** About 4 minutes with `--days 1`: all 16 series reconciled on connect, closed candles announced by the stream were fetched and stored, one deliberate client-side close was followed by a reconnect after 1 s and a second reconciliation, 1,668 messages, `/health` read 16 of 16 FRESH afterwards, then both accesses revoked. Not exercised for real: a network outage, the 24-hour disconnect, a server shutdown notice, a restriction.

## D-041: market details are fetched by the download command

`download` ends by fetching symbol rules and 24h tickers for BTCUSDT and ETHUSDT and storing them with the
existing fenced writers. It runs after the candles so that a recorded provider restriction has already stopped the
run. It uses the same REST permission and endpoints (D-038); nothing new is allowed. Tickers are a snapshot from
the last run (`/api/v1/markets` reports `NOT_EVALUATED` freshness). Since 2027-01 the live stream also refreshes the
tickers (not the rules) every 10 s, over the same REST permission, because a pretend buy is refused on a price older than
60 s and `download` cannot run beside the stream. A failed or refused refresh is reported and tried again.
First real run 2026-12-26: 2 rule rows and 2 tickers stored, `/api/v1/markets` showed both, access revoked after.
CoinGecko market cap and the order book are not fetched.

## D-042: fixes from the M2 closure review (changes D-039 and D-040)

* **Stream and outages.** A failed or slow 20-second clock check used to stop the stream for good, so a network
  blip never reached the reconnect logic. After the first measurement such a failure is now logged and retried;
  the old measurement expires after 10 minutes and the reconnect limit still ends a dead connection (about
  6 minutes of outage). A restriction or lost permission still stops at once.
* **Changed computer clock.** The clock file now also saves the system monotonic clock. If wall time and
  monotonic time disagree by more than 2 s about the measurement's age (clock moved either way, or a restart),
  `/health` has no trusted time until the next measurement. A sleeping computer may trigger this (safe side).
* **Limits.** The stream repairs only its `--days` window; after a longer stop run `download --days`. The check
  above protects `/health` only: inside a running download or stream a clock jumped forward between two
  measurements (up to 20 s for the stream) is not detected. Real long outages and Binance's 24-hour
  disconnect are covered by local tests only.

## D-043: Milestone 2 closed with a reduced scope

Owner decision, 2026-12-26. M2 is complete against its acceptance criteria: BTC and ETH candles on all eight
timeframes with no unexplained gaps, bad candles rejected and logged, reconnect recovers missed candles.
Deferred: CoinGecko market metadata (offline adapter only; connecting to it was never approved) and order book
snapshots (parser only). Limits are listed in docs/ROADMAP.md and D-042. CI run #128 on `main` passed.

## D-044: AI research starts offline, and number grounding is strict (2026-12-26)

`tradeplat/ai/` computes facts from stored candles, gives each a data ID, and treats the provider's reply as untrusted. The provider writes no factual sentence: it picks claims from a fixed list, the app checks each pick against the facts and writes the sentence, and one false pick rejects the reply. Its own words and its market-regime opinion are reported as unverified, and the words may not contain digits. This replaces a first version that only checked that each number existed in the cited data, which let a true number be used for a false statement. It also narrows the report format of CLAUDE.md Part 12: no free-text summary, risk, evidence or invalidation lists, because nothing can check them yet.

The only provider is `fake` (no model, key or network); choosing a real one is a later decision. The package imports nothing from paper, trading, signals, strategies or backtest, and a test holds that (D-004).

Limits: in the unverified commentary, a number written in words or a false statement without numbers is not caught. Reports are printed, not stored.

## D-045: pretend trades are placed from a local command (2026-12-27)

`python -m tradeplat.paper.cli` (`buy`, `sell`, `cancel`, `update`, `status`) is the first thing outside tests that writes the
paper journal. No HTTP endpoint places orders: there are no user accounts yet. Entries are market buys with a stop and
a target, judged by the risk engine using only stored rules and tickers. Default size is 95% of the largest the risk
budget and per-position limits allow, because the engine checks again at the fill price. `update` feeds stored closed
candles (1m by default; a symbol keeps the timeframe it was first fed). The database kill switch refuses new buys and
cancels waiting ones, including ones that were waiting at an earlier stop that has since been released (the stop's
audit note records the journal entry reached). `buy` and `sell` need the trusted exchange time (D-039) and refuse without it (a slow
clock would let a sell fill on an earlier candle); `cancel`, `update` and `status` fall back to the computer clock.
Stops and targets never use it. `cancel` takes only a
waiting buy. A manual order carries confidence 0 and regime UNKNOWN.

Limits: nothing runs automatically, so stops and targets act only when a command runs; editing `config/risk.toml` or
`config/paper.toml` makes an existing account unreadable; candle gaps are warned about, not repaired; no halt-resume
command.

## D-046: a flat position leaves no waiting order (2026-12-27, owner approved)

Found by the M5 acceptance tests: a stop that sold the rest after a partial take-profit stayed `PARTIALLY_FILLED`
with nothing to sell. After a new entry in that symbol, touching the old stop raised `LifecycleError` and rolled the
bar back every time, so the account could not advance. Now every order of the symbol still waiting is cancelled
(`sibling_flat`), including the exit that emptied the position. Journals already written are not repaired. No
such account is known to exist: only the unmerged `paper.cli` saves one outside tests, and it has not been run on real
data. An old one still rebuilds, but a new buy of the affected symbol is refused (`legacy_orphaned_exit`); other
symbols trade normally. If it had already accepted such a buy, then once a bar touches the old stop, that
bar and every retry are refused and rolled back: no wrong money is posted, but the new position's own stop and
target cannot run either, so such an account needs manual recovery (tested in `test_paper_m5_acceptance.py`).

## D-047: drawdown history and price correlation are calculated on request (2026-12-27)

`GET /paper/drawdown?timeframe=1h|1d` and `GET /paper/correlation`, both operator token, nothing stored. Drawdown
takes cash and holdings from the verified journal and prices from the stored closed candles; a held symbol without a
candle makes the point unknown, so `max_drawdown_pct` is only a lower bound when `unknown_points` is above zero.
Correlation is Pearson on daily returns over the last 30 stored days, at least 20 shared, otherwise no number.

Display only: the risk engine keeps its static `correlation_groups` and its own peak, which advances only at
submissions, so `/paper/risk` and the history can show different drawdowns. Limits: candle closes only; a corrected
candle changes the history; every point is recomputed and returned on each call.

Verification (2026-12-28, after the reviewer's audit): with no valued point `max_drawdown_pct` and `peak_equity` are
null, not zero; `max_drawdown_is_lower_bound` says when a point is unknown; both responses carry `candles_sha256` of
the candle rows used, so a correction is visible; only closed candles are read, all symbols in one query; drawdown
answers 409 if the journal head moved during the request. Correlation is descriptive, not a cause.

## D-048: first portfolio page, and two local-browser guards (2026-12-28, owner approved)

`/portfolio` is a static page like the price chart. It reads `/paper/portfolio` and `/paper/risk`, shows their text
unchanged, shows nothing if they describe different journal entries (3 tries), and keeps the operator token only in
memory. No write controls.

Guards: the app answers only to `localhost`, `127.0.0.1` and `[::1]` (against DNS rebinding), and refuses a non-GET
request whose `Origin` is another site. Kill-switch engage stays without a token on purpose, so anything can stop
trading; the reviewer asked for a token and the owner kept it open. Accepted risk: any program on this computer can
engage it, because it sends no `Origin`; the check only stops other websites.

Deferred by the owner: Next.js (with Vitest and Playwright) until there are more pages than plain files carry well, and
user accounts and roles until more than one person needs the app.

## D-049: pretend buys can be placed from the price chart (owner approved)

Supersedes D-045's "no HTTP endpoint places orders". `POST /paper/orders` needs the operator token and calls the same
function as `paper.cli buy`, so the kill switch, trusted exchange time, stored rules and price, and the risk engine all
apply unchanged. The page shows the order before it is sent. The caller sends a `request_id`; the same id is never
placed twice, and a different order under it is refused. Between processes (web and command) the journal's writer
fence refuses the overtaken one. Buy: a market buy with a stop and a target. Sell (added later, owner asked):
`POST /paper/sell` sells the whole holding by the same function as `paper.cli sell`, allowed during an emergency stop
because it only reduces risk. Cancel and update stay commands. Paper only: no
exchange is contacted and there is still no live path. Limits: one operator password, no user accounts; the review
step shows the last saved price, not the price at submission.

## D-050: the live stream fills pretend orders (owner asked, 2027-01)

After the stream stored new candles it runs the same step as `paper.cli update` (`auto_update`), so waiting buys and
sells fill and stops and targets are checked without anyone typing it. A failure is reported and tried again with the
next candle; it never stops the stream. A buy fill is refused inside the transaction that would save it when the emergency
stop is on; a stop pressed while that save is running waits for it and takes effect after. It writes to the account as one more journal writer: a web or command order
made in the same instant can be refused ("another writer") and has to be sent again, and the other way round the update
waits for the next candle. Limits: nothing is checked while the stream or the computer is off; the whole account is
rebuilt on each run, which will need caching once it is slow. Paper only.

## D-051: Claude can write the opinion part of the AI research (owner asked, 2027-01)

`AI_PROVIDER=claude` sends the computed market facts to Anthropic (`claude-opus-5-6`, low effort, at most 8000 tokens
a reply, official SDK). No account, position or order data is sent, and the model has no tools. Its reply goes through the
same checks as the pretend provider's: the app writes every factual sentence. It costs money, so the route then needs the
operator token and stops at 20 reports in 24 hours. A declined request is re-run on another model by Anthropic
(`fallbacks="default"`). The default stays `fake`. Limits: the daily count is in memory and reset by a restart; the
commentary is an unverified opinion; Anthropic keeps requests to this model for 30 days.
