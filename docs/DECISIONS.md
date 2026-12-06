# Engineering decisions

One entry per decision that changes scope, architecture or safety. Newest last. Never edit an old entry's decision: add a new entry that supersedes it.

---

## D-001: v1 trades spot only, long-only, no leverage (2026-12-07)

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

- **Ruff**: line length 120 (matches the existing code); rules E, F, W, I, B, UP, and S (bandit security rules). `Depends`/`Header` are allowed as defaults (FastAPI idiom). Tests may use `assert` and fake tokens.
- **Mypy**: `strict = true` with the Pydantic plugin, on `tradeplat/`.
- **Dependencies**: `pyproject.toml` holds ranges (`>=tested, <next major`), so compatible bug-fix releases install. `requirements-lock.txt` holds the exact versions tested, for reproducible installs. It was generated on Python 3.15 / Windows. The Docker image (Python 3.12) still installs from the ranges, which is a known gap: Milestone 1 makes the Docker build use the lock file once Docker is available.

## D-008: SQLite until Docker is available (2026-12-07)

There is no Docker on the dev machine. SQLite runs the same SQLAlchemy models. Alembic migrations (Milestone 1) must be added before the first Postgres deploy and before any table holds data worth keeping.
