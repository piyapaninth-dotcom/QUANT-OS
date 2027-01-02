# QUANT OS roadmap

Replaces `IMPLEMENTATION_PLAN.md` (kept for history). Scope: crypto **spot**, long-only, **paper trading only** (docs/DECISIONS.md D-002, D-011). Python 3.14 (D-009).

Legend: ✅ done (acceptance met, tests pass) · 🟡 in progress · ⬜ not started.
"Tested" means automated tests in `tests/` were actually run and passed.

| # | Milestone | Status |
|---|---|---|
| 0 | Safety & hygiene | ✅ 2026-12-07 |
| 1 | Foundation completion | ✅ 2026-12-07 (GitHub Actions CI green) |
| 2 | Market data (spot) | ✅ **2026-12-26, owner sign-off** (D-043); CoinGecko market cap and order book deferred. **Real data:** on 2026-12-24 a controlled run stored 26,748 BTCUSDT and ETHUSDT candles from Binance public data on all eight timeframes (7 days, at least 30 candles per series), nothing missing or rejected; a second run fetched only the newly closed candles. **Implemented:** candle storage, validation and immutability; worker lease and fencing; persistent provider restrictions; backfill and gap recovery; freshness and `/health`; read-only `/api/v1/candles` and `/api/v1/markets`; capability-gated real HTTPS session, on/off commands and download runner (D-038). On 2026-12-26 the download command also fetched and stored real symbol rules and 24h tickers for BTCUSDT and ETHUSDT; stored candles had no holes. Offline only: order-book parser, CoinGecko adapter. Trusted time for `/health` (D-039) and the live stream command (D-040) are implemented; the stream ran against Binance for about 4 minutes on 2026-12-25 and recovered from one deliberate disconnect. **Limits:** tickers are only as fresh as the last download run; the stream repairs only its `--days` window; long outages, the 24-hour disconnect and the D-042 fixes are tested locally only; no opt-in live smoke test. Scripted reconnect tests do not prove live WebSocket behaviour. History of each slice: docs/DECISIONS.md |
| 3 | Quantitative analytics | ✅ merged into `main` (D-021; `7723f71` and `665f058` are on `origin/main`): all roadmap M3 items exist in `tradeplat/analytics/` (12 indicators, volume and volatility analytics, market structure incl. HH/HL/LH/LL labels, multi-timeframe alignment of indicator series); 227 analytics tests and the full offline suite (1631 passed) pass locally; **Milestone 3 was merged into main at 665f058b861a5bfec0ba7137002133edc711d76b. GitHub Actions run #23 on main completed successfully.** Non-float MTF alignment is deferred to M4. Complete as scoped in D-021 |
| 4 | Strategies & signals | ✅ merged into `main` (fast-forward; `origin/main` is `4bc0f58ac1e3b0dcd025181e8fad950b86ef667b`, verified with git: the M4 branch tip is the same commit). D-022: four long-only research baselines, scoring, explanations, lifecycle, persistence codec, migration 0006 and a PostgreSQL repository. Pre-merge CI: run #24 on `98ae282` (2427 passed, 0 skipped) and run #25 on `9483e1d` passed. Post-merge CI run #27 on `main` is recorded as successful in the product owner's review; **it was not re-read when this row was updated.** Research baselines only, not validated or profitable; no live provider access, no trading |
| 5 | Paper exchange & ledger | ✅ **2026-12-27, owner sign-off** (D-046; CI on `2da4d16` passed, PostgreSQL 16 included). First part merged at `d0f528a` (CI run #92). In-memory exchange in `tradeplat/paper/` (double-entry Decimal ledger, conservative OHLCV fills, market/limit/stop/take-profit, partial fills, fees, slippage, expiry, idempotent bars and entries, risk engine before every entry, halt, reconcile, exact numeric policy), order events with a diagnostic replay (G4-C-D1..D3), a durable-journal core (gapless sequence, SHA-256 chain, single-writer epoch, idempotent retry, conflict log), the exchange committing one journal unit per operation (journal commit is the commit point; any refusal restores all in-memory state), journal-driven recovery verification with three separate predicates (load_eligible, state_verified, may_resume_entries), a read-only `portfolio_snapshot()` with explicit valuation units, and audited operator resume and integrity clearance (allow-list `QUANT_OPERATOR_IDS`). Migration `0008_paper_journal` (after 0006; joined with M2's 0007 by 0009) exists. SQL-backed journal (`SqlJournal`), a writing rebuild from the journal (`rebuild_exchange`, D-026/D-027) and read-only `/paper` orders, trades and reconciliation endpoints. **Local command** `python -m tradeplat.paper.cli` places and sells pretend trades (D-045). **Not built, and not needed for sign-off:** anything that starts the rebuild or processes candles automatically (no worker or service wiring), authentication for operator actions, `/api/v1/paper/*` endpoints that place or change orders, external hash anchoring (declined, D-023). Limits: OHLCV fills, taker fee on every fill, caller-supplied marks, an account that accepted a new buy beside a pre-D-046 leftover exit needs manual recovery, a valid chain proves consistency not authenticity against someone who can rewrite it entirely |
| 6 | Backtesting lab | ✅ **2026-12-21, owner sign-off.** Merged into `main`. GitHub Actions run #93 on `ea24bf3`: Python 3.14.10, PostgreSQL 16, 3855 passed, 0 skipped, all jobs green (M6 itself stores nothing in a database). Event-driven runner over the paper exchange, in/out-of-sample split, walk-forward, parameter sensitivity, Monte Carlo, execution metrics (version 3) with a buy-and-hold benchmark, fingerprinted records (docs/BACKTESTING.md, D-028). Limits: one symbol, long only, only the trend-following strategy, no funding or portfolio simulation, no database storage |
| 7 | Portfolio & risk APIs | ✅ **2026-12-28, owner sign-off** (D-029..D-031, D-047; CI run #143 on `0a867f9` passed). `GET /paper/portfolio` and `/paper/risk` (operator token) over a verified journal. Drawdown history and price correlation are calculated from the journal and stored candles (D-047), display only. Nothing in the running app creates a paper journal yet (only the local `paper.cli` does). Paths have no `/api/v1` prefix, like the other endpoints (D-025); rejected orders are in `/paper/risk` under `events` |
| 8 | AI research copilot | ✅ Offline part, signed off by the owner 2026-12-26: `python -m tradeplat.ai.research` with a pretend provider, also shown under the price chart (`/api/v1/ai/report`). Not built: a real AI provider, news, portfolio-aware research, stored reports. AI-driven trading is not allowed (D-004) |
| 9 | Frontend | 🟡 Started: read-only price chart at `/` and portfolio page with order and trade history, drawdown by day and price correlation at `/portfolio` (D-047, D-048), and a Risk Center at `/risk` (emergency stop, limit use, refused orders, configured limits), a Markets page at `/markets` (stored 24h snapshots, search; no market cap or watchlists) a Strategy Lab at `/lab` (one on-request backtest of trend following, nothing saved; no settings editor, comparison or walk-forward view), an Overview at `/overview` (account, safety state, positions, last trades, value-by-day line; no signals), a read-only Settings page at `/settings` (setup, paper rules, health; no editing, watchlists or notifications), pretend buy and sell-all under the price chart (D-049; cancel and update are still commands), and an AI Research page at `/research` (pretend provider only), all plain pages. User accounts and Next.js are deferred by the owner. The other pages are not built |
| 10 | Hardening & release | ✅ **2026-12-31, owner sign-off** as a paper-trading release candidate (code at `45412f4`, CI passed). Manual backup and restore with a records check (`python -m tradeplat.backup`, docs/DATABASE.md). No schedule. Browser safety headers, `/docs` off and a limit on wrong operator tokens are in place. Deferred: backup encryption and retention, removing inline scripts so the browser policy can forbid them. Database failure drills done (`tests/test_failure_drills.py`). Performance measured for the paper account (see the risk register). Security review done 2026-12-31: no critical finding; a released emergency stop letting an old buy fill, and no request size limit, are fixed. Its minor points are open (docs/SECURITY.md, Known weaknesses); trading math and strategies were not reviewed in depth. Documentation review done 2026-12-31. **Accepted limits at sign-off:** the PowerShell backup commands for Compose have not been tried on Windows with Docker; restoring a backup that shows network access ON and then revoking it is untested; a real price download inside Docker has never been run. No monitoring and no scheduled backups |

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

**Status:** see the table above and docs/API.md. Real-network ingestion has run once (D-038); the live stream command has run once (D-040).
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
| Migrations 0007 and 0008 both follow 0006 | Medium | ✅ Resolved 2026-12-23: joined by `0009` (D-036); a journal written at 0008 survives the upgrade (tested on PostgreSQL in CI run #106) |
| No user accounts, CORS or general rate limiting (only wrong operator tokens are limited): localhost only | Medium | M9 |
| The browser policy still allows inline scripts | Low | Use script hashes or separate files |
| Backups are manual and unencrypted, with no retention rule | Low | Deferred |
| Every paper read and command re-verifies the whole journal, so time grows with its length. Measured 2026-12-31 on the development PC (throwaway SQLite, one symbol, about 282 round trips reached): at 100 round trips `/paper/portfolio` 0.5s, a buy 0.4s; at 250, 1.1s and 0.7s. The portfolio page makes six such reads per refresh. Candle, chart and PostgreSQL speed not measured | Low | Revisit near 500 round trips: verify once per read, or keep the verified result until the journal head changes (that would stop noticing an edited old row, so decide first) |
| Duplicate-trade protection relies on the caller's `seen_trade_ids` | Medium | ✅ The paper exchange keeps the ids and a rebuild restores them from the journal |
| Correlation groups are static (the measured correlation is display only) | Low | Deferred |
| Under Docker Compose, network access could not be switched on (the container could not write its identity file) | Medium | ✅ Fixed: a `state` volume, checked in the CI Docker job. A real download inside Docker has not been run |
| Minor security points from the 2026-12-31 review (docs/SECURITY.md, Known weaknesses) | Low | Before anything beyond one local user |
| `starlette.testclient` deprecation warning (`httpx`) | Low | Watch upstream |
