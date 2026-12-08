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

**Status.** Implemented in `tradeplat/market_data/ingestion_cycle.py` on `feat/milestone-2.3d-ingestion-cycle`; local checks passed. Milestone 2.3d passed PostgreSQL 16 integration testing in GitHub Actions run #14 on the feature branch (commit `0c30f22`): 1191 passed, 0 failed, 0 skipped, including its tests for takeover and expiry during a fetch, renewal, lock timeout, rollback, lost commit and full-window storage. The earlier run #13 failed on two tests that shared a fake clock between database runs; a separate test-only commit fixed this, with no production-code change. Merge into `main` is pending. The tests support the behaviour below for the cases they cover; they do not prove it for every timing. No migration or dependency was added.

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
