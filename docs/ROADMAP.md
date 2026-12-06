# QUANT OS roadmap

Replaces `IMPLEMENTATION_PLAN.md` (kept for history). Scope: crypto **spot**, long-only, **paper trading only** (docs/DECISIONS.md D-001, D-002).

Legend: ✅ done (acceptance met, tests pass) · 🟡 in progress · ⬜ not started.
"Tested" means automated tests in `tests/` were actually run and passed.

| # | Milestone | Status |
|---|---|---|
| 0 | Safety & hygiene | ✅ 2026-12-07 |
| 1 | Foundation completion | ⬜ |
| 2 | Market data (spot) | ⬜ |
| 3 | Quantitative analytics | ⬜ |
| 4 | Strategies & signals | ⬜ |
| 5 | Paper exchange & ledger | ⬜ |
| 6 | Backtesting lab | ⬜ |
| 7 | Portfolio & risk APIs | ⬜ |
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

## M1: Foundation completion

**Depends on:** M0.

| Task | Notes |
|---|---|
| Alembic, with a baseline migration of the 3 current tables | Replaces `create_all` |
| `SPOT` market type in schemas (leverage = 1, LONG only) | D-001; perpetual code untouched |
| Docker build uses `requirements-lock.txt` | Needs Docker Desktop installed |
| GitHub Actions: pytest, ruff, mypy, pip-audit | Needs a GitHub remote |
| Audit `actor` taken from auth, not from the request body | Low-severity issue carried from the audit |

**Acceptance:** a fresh clone becomes a passing test suite and a running API using only the README commands. `alembic upgrade head` then `downgrade base` works on an empty DB.
**Tests:** migration up/down on SQLite. Spot-proposal schema tests (SHORT rejected, leverage ≠ 1 rejected).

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
| Audit `actor` is supplied by the caller (can be spoofed) | Low | M1 |
| `create_all` instead of migrations | Medium | M1 |
| Docker setup never run (no Docker on dev machine) | Medium | M1 |
| Lock file built on Python 3.15/Windows; Docker uses 3.12 | Low | M1 |
| No user accounts / rate limiting / CORS: localhost only | Medium | M9 |
| Duplicate-trade protection relies on the caller's `seen_trade_ids` | Medium | M5 (persisted idempotency keys) |
| Correlation groups are static | Low | M3/M7 |
| `starlette.testclient` deprecation warning (`httpx`) | Low | Watch upstream |
