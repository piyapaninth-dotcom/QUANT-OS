# QUANT OS roadmap

Replaces `IMPLEMENTATION_PLAN.md` (kept for history). Scope: crypto **spot**, long-only, **paper trading only** (docs/DECISIONS.md D-002, D-011). Python 3.14 (D-009).

Legend: ✅ done (acceptance met, tests pass) · 🟡 in progress · ⬜ not started.
"Tested" means automated tests in `tests/` were actually run and passed.

| # | Milestone | Status |
|---|---|---|
| 0 | Safety & hygiene | ✅ 2026-12-07 |
| 1 | Foundation completion | ✅ 2026-12-07 (GitHub Actions CI green) |
| 2 | Market data (spot) | 🟡 **in progress, NOT complete, NOT merged.** **Update 2026-12-14 (HEAD `4bfa056`; D-035):** the database-backed capability authorization schema (migration 0007), the capability request gate, the disabled factory and the mock-only scoped network session are implemented. C8e: completed and CI-verified. C8f-D (PostgreSQL tests of the scoped session): committed and **run-level CI-green only** (runs `49165783405`, `49170127523`, `49172356706`); the Pytest summaries of those green runs were NOT read, so no passed-count is claimed for them. C8f-E (documentation): pending review. C8f-F (owner decisions): pending. C9 (controlled public-data validation): **not authorized**. C10 (merge to `main`): **not authorized**. No real request has been made; the factory is disabled and the transport is `MockTransport`-only. The text below is the earlier record, kept as written. Branch `feature/m2-market-data-completion` at `ade0a96`, GitHub Actions run #43 passed (ruff, mypy 102 files, PostgreSQL 16 pytest: 3902 passed, 1 skipped, 8 warnings; run-level success). **Offline components, CI-verified:** candle storage, validation and immutability; provider-state gate; offline ingestion cycle, backfill and gap planning; freshness evaluator and the `/health` market-data section (UNKNOWN without a trusted-time supplier); read-only `/api/v1/candles` and `/api/v1/markets` (docs/API.md); metadata change policy and lease-fenced symbol-rule/ticker writers (D-032); strict offline order-book snapshot parser; ASCII-only digit parsing in the Binance numeric parser and the used-weight header. **CoinGecko metadata (D-033), offline only:** C6a foundation and C6b adapter implemented on synthetic fixtures; compatibility with the real provider is UNVERIFIED. **Stream recovery (D-034), offline only, CI-tested:** pure kline-notification parser, pure recovery state machine, scripted integration with the REST backfill (REST stays the only candle writer) and PostgreSQL recovery and fencing tests; the scripted reconnect tests do not prove live WebSocket behaviour. **Pending:** actual WebSocket client, runtime supervisor, stream-specific provider-state permission, operational trusted-time supplier, M2-C8 real-network safety contract, M2-C9 controlled public-data validation (needs separate owner authorization), M2-C10 final acceptance and merge. Nothing calls the metadata writers yet; no live ingestion exists. **Earlier history, kept as recorded:** in progress: 2.0 ✅, 2.1 storage ✅ (pushed, CI green on PostgreSQL 16), 2.2 Binance public REST adapter ✅ implemented, awaiting review (D-016). **2.3a trusted clock ✅ (`7479463`; CI run #6 green as reported by the product owner).** **2.3b worker lease and fencing ✅ merged into `main` (`0753a4f`) (`lease.py`, migration 0003, D-017): local checks and GitHub Actions run #7, including PostgreSQL 16, passed (`f013a9f`).** **2.3c safe repository writers ✅ merged into `main` (`10c3520`) (D-018): same-key retry and sync state; GitHub Actions run #12 on `main`, including PostgreSQL 16, passed.** **2.3d single ingestion cycle 🟡 implemented on branch `feat/milestone-2.3d-ingestion-cycle`, offline only (fake exchange replies, BTCUSDT 1m) (D-019): local checks and GitHub Actions run #14, including PostgreSQL 16, passed (`0c30f22`); since merged into `main` (the 2.3d commits are contained in `main` at `c88e173`, verified with `git branch --contains`; run #14 was on the feature branch, a CI run on `main` after the merge is not recorded here).** **`provider_state` (D-020) ✅ on branch `feature/p23-provider-state-safety`, since merged into `main` (`c9bf294` is an ancestor of `origin/main`, checked 2026-12-10 with `git merge-base --is-ancestor`):** pure policy, gate interface, transport wiring, migrations 0004 and 0005, the PostgreSQL gate and the audited manual-clearance command are implemented and CI-verified on PostgreSQL 16 (GitHub Actions run #19 on `c9bf294`: 1704 passed, 0 skipped; ruff, mypy, Alembic, pip-audit, Docker green). Real-network transports stay refused; no worker, no live ingestion, 2.3e not started; NOT production-ready. The real-network trust rule is deferred and required before any real polling (S8 classification in D-020). **Required in 2.3:** `min(exchange_now, local_now)` closure (fail closed), and same-slot insert recovery: catch IntegrityError, roll back, retry in a fresh transaction, re-read, record differing values as an issue, never drop the loser's data (D-015 addendum) | |
| 3 | Quantitative analytics | ✅ merged into `main` (D-021; `7723f71` and `665f058` are on `origin/main`): all roadmap M3 items exist in `tradeplat/analytics/` (12 indicators, volume and volatility analytics, market structure incl. HH/HL/LH/LL labels, multi-timeframe alignment of indicator series); 227 analytics tests and the full offline suite (1631 passed) pass locally; **Milestone 3 was merged into main at 665f058b861a5bfec0ba7137002133edc711d76b. GitHub Actions run #23 on main completed successfully.** Non-float MTF alignment is deferred to M4. Complete as scoped in D-021 |
| 4 | Strategies & signals | ✅ merged into `main` (fast-forward; `origin/main` is `4bc0f58ac1e3b0dcd025181e8fad950b86ef667b`, verified with git: the M4 branch tip is the same commit). D-022: four long-only research baselines, scoring, explanations, lifecycle, persistence codec, migration 0006 and a PostgreSQL repository. Pre-merge CI: run #24 on `98ae282` (2427 passed, 0 skipped) and run #25 on `9483e1d` passed. Post-merge CI run #27 on `main` is recorded as successful in the product owner's review; **it was not re-read when this row was updated.** Research baselines only, not validated or profitable; no live provider access, no trading |
| 5 | Paper exchange & ledger | 🟡 **On `main` (`d0f528a`, from `feature/m5-paper-exchange`); GitHub Actions run #92 on `main` passed, PostgreSQL 16 included. Gaps listed below.** In-memory exchange in `tradeplat/paper/` (double-entry Decimal ledger, conservative OHLCV fills, market/limit/stop/take-profit, partial fills, fees, slippage, expiry, idempotent bars and entries, risk engine before every entry, halt, reconcile, exact numeric policy), order events with a diagnostic replay (G4-C-D1..D3), a durable-journal core (gapless sequence, SHA-256 chain, single-writer epoch, idempotent retry, conflict log), the exchange committing one journal unit per operation (journal commit is the commit point; any refusal restores all in-memory state), journal-driven recovery verification with three separate predicates (load_eligible, state_verified, may_resume_entries), a read-only `portfolio_snapshot()` with explicit valuation units, and audited operator resume and integrity clearance (allow-list `QUANT_OPERATOR_IDS`). Migration `0008_paper_journal` (after 0006; M2's 0007 stays independent, merge later) exists. SQL-backed journal (`SqlJournal`), a writing rebuild from the journal (`rebuild_exchange`, D-026/D-027) and read-only `/paper` orders, trades and reconciliation endpoints. **Not done:** anything that starts the rebuild automatically (no worker or service wiring), authentication for operator actions, `/api/v1/paper/*` endpoints that place or change orders, external hash anchoring (declined, D-023). Limits: OHLCV fills, taker fee on every fill, caller-supplied marks, a valid chain proves consistency not authenticity against someone who can rewrite it entirely |
| 6 | Backtesting lab | ✅ **2026-12-21, owner sign-off.** Merged into `main`. GitHub Actions run #93 on `ea24bf3`: Python 3.14.10, PostgreSQL 16, 3855 passed, 0 skipped, all jobs green (M6 itself stores nothing in a database). Event-driven runner over the paper exchange, in/out-of-sample split, walk-forward, parameter sensitivity, Monte Carlo, execution metrics (version 3) with a buy-and-hold benchmark, fingerprinted records (docs/BACKTESTING.md, D-028). Limits: one symbol, long only, only the trend-following strategy, no funding or portfolio simulation, no database storage |
| 7 | Portfolio & risk APIs | 🟡 On `main` (D-029..D-031): `GET /paper/portfolio` and `/paper/risk` (operator token) over a verified journal. Deferred, so M7 is not complete as scoped: price correlation and drawdown history need stored price and equity history. Paths have no `/api/v1` prefix, like the other endpoints (D-025); rejected orders are in `/paper/risk` under `events` |
| 8 | AI research copilot | ⬜ |
| 9 | Frontend | ⬜ |
| 10 | Hardening & release | ⬜ |

Every milestone also requires: `pytest`, `ruff check .` and `mypy` pass, and the docs it touches are updated.

---

## M0: Safety & hygiene ✅

| Task | Result |
|---|---|
| Initial commit of the existing work | `c3212fa` |
| Fix blank `OPERATOR_TOKEN` auth bypass + regression tests | D-003 |
| Remove LIVE/TESTNET/SHADOW modes and exchange-key slots | D-002 |
| `.gitignore`: IDE, caches, `.env.*` | done |
| Ruff + Mypy (strict) configured, clean | D-007 |
| Dependency ranges + `requirements-lock.txt` | D-007 |
| `docs/ROADMAP.md`, `docs/DECISIONS.md` | this file |

## M1: Foundation completion ✅

**Depends on:** M0.

| Task | Result |
|---|---|
| Python 3.14 everywhere (venv, Docker, CI) | D-009 |
| Alembic, reviewed baseline `0001`, explicit `alembic upgrade head`; app refuses an outdated schema | D-010, DATABASE.md |
| Spot only: perpetual code removed, perpetual tests replaced with spot tests, generic controls kept | D-011 |
| Server-controlled audit identity (`local-operator` / `unauthenticated`) | D-012 |
| Pinned Docker images + actions, lock file as constraints, Compose requires `POSTGRES_PASSWORD` | D-013 |
| GitHub Actions: Ruff, strict Mypy, pytest (SQLite + PostgreSQL 16), `alembic check`, pip-audit, Docker build + Compose startup + `/health` | `.github/workflows/ci.yml` |

**Acceptance:** tests, Ruff and Mypy pass on Python 3.14. Migrations round-trip with no drift on SQLite (locally) and PostgreSQL 16 (CI). The documented startup sequence works: verified locally on SQLite, and by the CI Docker job on PostgreSQL.
**CI result:** ✅ the first GitHub Actions run on `main` passed (2026-12-07, commit `02e3051`):
- `checks` job: Ruff · strict Mypy · pytest, including the PostgreSQL 16 migration integration tests · `alembic check` · pip-audit security audit.
- `docker` job: image build · Compose refuses an empty `POSTGRES_PASSWORD` · app refuses an unmigrated database · explicit `alembic upgrade head` · `/health` smoke test (`ok`, `PAPER`, `live_trading_enabled: false`).

## M2: Market data (spot)

**Depends on:** M1 (migrations for the candle tables).

| Task | Notes |
|---|---|
| Provider interface + canonical `Candle`/`Ticker` model | Exchange code stays inside adapters |
| Binance spot public REST adapter: candles, 24h ticker, order book, exchange rules | Verify API terms and rate limits first |
| CoinGecko metadata adapter (market cap) | Verify free-tier terms |
| Candle table keyed `(exchange, symbol, timeframe, open_time)`, upsert | Stores provenance + fetch time |
| Validation: OHLC sanity, duplicates, gaps, outliers, stale data, open vs closed candle | Never trust the last candle as closed |
| Backfill and gap recovery | |
| WebSocket live stream with reconnect + backfill after reconnect | |
| Freshness registry on `/health`; `/api/v1/markets`, `/candles` endpoints | |

**Status:** see the table above and docs/API.md. Acceptance below is NOT yet met: no real-network ingestion has run.
**Acceptance:** BTC and ETH candles for all 8 timeframes stored with no unexplained gaps. Bad candles are rejected and logged. Reconnecting recovers the missed candles.
**Tests:** recorded API responses as fixtures (no network in the normal test run). Validation tests with deliberately broken candles. One opt-in live smoke test.

## M3: Quantitative analytics

**Depends on:** M2 (candle model).

| Task | Notes |
|---|---|
| Indicators: SMA, EMA, RSI, MACD, Bollinger, ATR, ADX, VWAP, OBV, Stoch RSI, CCI, Donchian | Pure functions; documented warm-up |
| Market structure: swings, HH/HL/LH/LL, BOS, CHoCH, S/R zones, breakouts | Deterministic |
| Volume: relative volume, spikes, divergence, VWAP deviation | |
| Volatility: ATR %, historical volatility, expansion/contraction, regime | |
| Multi-timeframe context with source timeframe + candle timestamp | |

**Acceptance:** every indicator matches published or independently computed reference values. The value at bar *t* is identical whether or not later bars exist (no look-ahead).
**Tests:** known-value numeric tests and a truncation test for look-ahead, for each indicator.

## M4: Strategies & signals

**Depends on:** M3.

| Task | Notes |
|---|---|
| `BaseStrategy` interface + registry, versioned configs | |
| Trend-following, mean-reversion, breakout, momentum baselines (long-only) | Research baselines, not proven |
| `Signal` schema/table with all CLAUDE.md Part 7 fields | |
| Confluence scoring without double-counting correlated indicators | |
| Explanation: supporting/contradicting evidence, invalidation, expiry | |

**Acceptance:** the same candles and config always produce the same signal, which links back to the candle timestamps it used.
**Tests:** determinism, expiry, and invalid-config rejection tests.

## M5: Paper exchange & ledger (before backtesting: D-006)

**Depends on:** M4, plus the risk engine (exists).

| Task | Notes |
|---|---|
| Orders: market, limit, stop-loss, take-profit; cancel; expire | Spot, long-only |
| Fill model: no fill on mere touch; conservative when SL and TP both hit in one candle; partial fills | Documented OHLCV limitations |
| Fees + slippage, always visible | |
| Double-entry ledger in `Decimal`; balances derived from ledger | |
| Idempotency keys: one event applied once | |
| Risk engine called before every order; rejections stored as `RiskEvent` | Never bypassable |
| Reconciliation: positions vs ledger | |
| `/api/v1/paper/orders`, `/trades` | |

**Acceptance:** a full lifecycle (order → fill → position → close → P&L) reconciles to the cent. Replaying an event changes nothing. A risk rejection blocks the order and is recorded.
**Tests:** accounting tests with hand-computed expected balances, duplicate-event tests, fill-model edge cases.

## M6: Backtesting lab

**Depends on:** M5 (reuses the fill model and accounting).

| Task | Notes |
|---|---|
| Event-driven simulator over stored candles | |
| Metrics: returns, win rate, profit factor, expectancy, max DD, Sharpe/Sortino/Calmar, exposure, turnover | Annualization documented |
| In/out-of-sample split, walk-forward, parameter sensitivity, Monte Carlo | Fixed seeds |
| Immutable run records: dataset version, strategy version, params, assumptions | |

**Acceptance:** an identical config gives identical results. Metrics match hand calculations on a small fixture.
**Tests:** reproducibility test, metric tests, look-ahead guard test.

## M7: Portfolio & risk APIs

**Depends on:** M5.
**Tasks:** valuation, allocation, realized/unrealized P&L, drawdown, correlation, concentration. `/api/v1/portfolio/*`, `/api/v1/risk/status`, `/risk/events`.
**Acceptance:** every number the API returns can be recomputed from the ledger.
**Tests:** API vs ledger reconciliation tests.

## M8: AI research copilot

**Depends on:** M4, M7.
**Tasks:** provider-independent adapter configured by env. Context built only from internal data IDs. Schema-validated reports. Injection-safe prompts (external text delimited as data). No order path (D-004).
**Acceptance:** a report containing a number not present in its cited data is rejected. AI output can't reach the order API.
**Tests:** schema validation, grounding, and prompt-injection fixtures. Tests use a fake provider, with no network.

## M9: Frontend

**Depends on:** M7 (M8 for the AI page).
**Tasks:** real user accounts and roles first. Then the Next.js pages: Overview, Markets, Trading Terminal, Portfolio, Risk Center, Strategy Lab, AI Research, Settings. Demo data clearly labeled.
**Acceptance:** every control calls a working endpoint; there are no decorative controls.
**Tests:** Vitest unit tests, Playwright end-to-end tests for the critical flows.

## M10: Hardening & release

**Depends on:** all.
**Tasks:** failure drills (data-provider outage, DB restart), security review, performance check, backup/restore test, documentation review.
**Acceptance:** no unresolved critical security or financial-integrity defects. A reproducible release candidate exists.

---

## Known issues / risk register

| Issue | Severity | Planned |
|---|---|---|
| Docker image and Compose never run on a real Docker host yet (no Docker on dev machine) | Medium | ✅ Resolved 2026-12-07: CI `docker` job green |
| Lock file is frozen on Windows; Linux wheels verified, but Linux-only transitive deps would be unpinned | Low | Revisit if CI shows drift |
| SQLite returns times without timezone; Postgres keeps it | Low | Market data stores times as UTC milliseconds and reads timestamps through `as_utc()` (2.1). Guard any new code that compares DB times |
| No GitHub remote yet: CI never executed | Medium | ✅ Resolved 2026-12-07: pushed to GitHub, CI green |
| 2.1 PostgreSQL behaviour (NUMERIC, correction race, rollback triggers, alembic check) has only run on SQLite so far | Medium | The tests exist (`tests/test_market_integrity.py`, `test_market_postgres.py`, parametrized `empty_db`/`migrated_db`) and run on the CI PostgreSQL 16 service; first CI run must be green before 2.2 relies on them |
| `store_candles` does not check candle closure; same-slot insert race rolls back the loser's whole batch | Medium | Retry implemented in 2.3c (D-018), merged into `main`. Closure rule: applied by the offline 2.3d cycle (D-019), passed CI on its feature branch (run #14), since merged into `main`; `store_candles` itself still does not check it |
| Migration 0007 (M2 network authorization, `ad68dbd`) exists only on `feature/m2-market-data-completion`; 0008 follows 0006 here | Medium | Whichever branch merges second MUST add an Alembic merge revision (`down_revision = ("0007", "0008")`) in the same change; two heads make `alembic upgrade head` fail. Do not renumber either. Also check 0007 against 0008 on PostgreSQL in CI |
| No user accounts / rate limiting / CORS: localhost only | Medium | M9 |
| Duplicate-trade protection relies on the caller's `seen_trade_ids` | Medium | M5 (persisted idempotency keys) |
| Correlation groups are static | Low | M3/M7 |
| `starlette.testclient` deprecation warning (`httpx`) | Low | Watch upstream |
