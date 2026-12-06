# QUANT OS (package: `tradeplat`): crypto market intelligence and paper-trading platform

**Status: Milestone 0 (safety & hygiene) done.** No market data, strategies or order simulation yet.

**Paper trading only.** There is no live or testnet mode and no setting for exchange trading keys; nothing here can place a real order. v1 covers spot markets, long-only.

See [docs/ROADMAP.md](docs/ROADMAP.md) for what exists and what's next, [docs/DECISIONS.md](docs/DECISIONS.md) for why, and [docs/](docs/) for design.

## Quick start (Windows / PowerShell)

```powershell
python -m venv .venv
```
```powershell
.venv\Scripts\pip install -e ".[dev]"
```
```powershell
Copy-Item .env.example .env
```
```powershell
.venv\Scripts\python -m pytest -q
```
```powershell
.venv\Scripts\ruff check .
```
```powershell
.venv\Scripts\mypy
```
```powershell
.venv\Scripts\uvicorn tradeplat.api.main:app --host 127.0.0.1 --port 8000
```

Keep `--host 127.0.0.1`: the API has no user accounts yet and must not be reachable from other machines.

Then open http://localhost:8000/health or http://localhost:8000/docs.

## With Docker (Postgres/TimescaleDB)

```powershell
docker compose up --build
```

## Endpoints (Phase 1)

| Method | Path | Auth | Purpose |
|---|---|---|---|
| GET | `/health` | – | DB, mode, kill switch, risk config hash |
| GET | `/risk/config` | – | Current risk limits (read-only) |
| POST | `/kill-switch/engage` | – | Stop all new trading. Body `{"reason": "..."}` |
| POST | `/kill-switch/release` | operator token | Resume. Body `{"reason": "..."}` |
| GET | `/audit` | operator token | Recent audit entries |

Operator token: set `OPERATOR_TOKEN` in `.env` (generate with `python -c "import secrets; print(secrets.token_urlsafe(32))"`), send `Authorization: Bearer <token>`. If it is blank, the protected endpoints stay locked (HTTP 503).

## Changing risk limits

Edit `config/risk.toml`, restart. The app never writes this file. The SHA-256 of the file is shown on `/health` and stored with every risk decision.

## Docs

- [Architecture](docs/ARCHITECTURE.md)
- [Agent design](docs/AGENT_DESIGN.md)
- [Risk management](docs/RISK_MANAGEMENT.md)
- [Execution engine](docs/EXECUTION_ENGINE.md)
- [Data pipeline](docs/DATA_PIPELINE.md)
- [Security](docs/SECURITY.md)
