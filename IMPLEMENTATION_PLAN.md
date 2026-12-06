# Implementation plan and status

> **Superseded by [docs/ROADMAP.md](docs/ROADMAP.md)** (2026-12-07). Kept for history. It describes the original Binance-futures design with testnet/live phases; v1 is now spot, paper-only (docs/DECISIONS.md D-001, D-002).

Legend: ✅ implemented + tested · 🟡 partial · ⬜ not started. "Tested" means automated tests in `tests/` pass; nothing has been verified against a real exchange yet.

## Status

| Phase | Item | Status | Evidence / notes |
|---|---|---|---|
| 1 | Architecture + design docs | ✅ | `docs/` |
| 1 | Settings, trading modes, live gate, test-mode key guard | ✅ | `test_config_and_api.py` |
| 1 | JSON logging with secret redaction | ✅ | `test_redaction` |
| 1 | DB models (audit, risk decisions, system state), SQLite | ✅ | API tests use a temp SQLite DB |
| 1 | Health, kill switch, audit API | ✅ | `test_health`, `test_kill_switch_flow`, manual uvicorn smoke run |
| 1 | Shared schemas (TradeProposal, AgentReport, snapshots, RiskDecision) | ✅ | `test_schemas.py` |
| 1→6 | Deterministic risk engine + linear USDT-M sizing (pulled forward: other phases build on it) | ✅ | `test_risk.py`, `test_sizing.py` (all 19 rules + exchange filters) |
| 1 | Dockerfile + compose (Postgres/TimescaleDB) | 🟡 | Written, **not run**: no Docker on the dev machine |
| 1 | Alembic migrations | ⬜ | `create_all` for now; needed before first Postgres deploy |
| 1 | CI (pytest + pip-audit) | ⬜ | Needs a Git remote |
| 2 | Market data (REST client, WS, backfill, gap detection, storage) | ⬜ | |
| 3 | Indicators, structure, volume, derivatives, regime | ⬜ | |
| 4 | Agent framework + 11 agents | ⬜ | |
| 5 | Strategy interface, swing/day/scalp (scalp disabled) | ⬜ | |
| 6 | Approval service, risk decision persistence, portfolio snapshot builder | ⬜ | engine exists; wiring does not |
| 7 | Binance testnet adapter, order state machine, reconciliation, paper exchange | ⬜ | |
| 8 | Backtester, walk-forward, cost model, metrics | ⬜ | |
| 9 | Journal, post-trade analysis, calibration, proposals, rollback | ⬜ | |
| 10 | Next.js dashboard, Telegram alerts | ⬜ | |
| 11–13 | E2E failure drills, paper run, live prep | ⬜ | |

## Next: Phase 2 (market data)

1. Alembic + Postgres migration baseline.
2. `market_data/binance_rest.py`: public endpoints (time, exchangeInfo, klines, premiumIndex, fundingRate, openInterest, depth), weight tracking, 429/418 handling, retry with backoff. Tests use recorded fixtures; one opt-in live smoke test against public `demo-fapi` endpoints.
3. Candle storage with `(symbol, interval, open_time)` upsert, gap detection, backfill.
4. WS client for the `/market` and `/public` routes with reconnect + post-reconnect backfill.
5. `SymbolRules` built from exchangeInfo → feeds the risk engine.
6. Freshness registry exposed on `/health`.

## Known risks

- Liquidation price is an isolated-margin approximation; must use exchange-reported values once positions exist.
- Correlation groups are static.
- Daily/weekly loss uses realized + current unrealized; if `equity` already includes unrealized PnL, the drawdown check counts it once and the loss checks count it explicitly (intended, conservative).
- Python 3.15 on the dev box vs 3.12 in Docker: keep code 3.12-compatible.
