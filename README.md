# tradeplat: multi-agent AI futures trading platform (Binance USDⓈ-M)

**Status: Phase 1 (foundation).** No market data, agents, strategies or order execution yet. Nothing here places orders. Live trading is disabled by default and stays disabled until you deliberately enable it.

See [IMPLEMENTATION_PLAN.md](IMPLEMENTATION_PLAN.md) for what exists and what doesn't, and [docs/](docs/) for design.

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
.venv\Scripts\uvicorn tradeplat.api.main:app --port 8000
```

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

Operator token: set `OPERATOR_TOKEN` in `.env`, send `Authorization: Bearer <token>`.

## Changing risk limits

Edit `config/risk.toml`, restart. The app never writes this file. The SHA-256 of the file is shown on `/health` and stored with every risk decision.

## Docs

- [Architecture](docs/ARCHITECTURE.md)
- [Agent design](docs/AGENT_DESIGN.md)
- [Risk management](docs/RISK_MANAGEMENT.md)
- [Execution engine](docs/EXECUTION_ENGINE.md)
- [Data pipeline](docs/DATA_PIPELINE.md)
- [Security](docs/SECURITY.md)
