# QUANT OS (package: `tradeplat`): crypto market intelligence and paper-trading platform

**Status: Milestone 1 (foundation) done.** No market data, strategies or order simulation yet.

**Paper trading only.** There is no live or testnet mode and no setting for exchange trading keys; nothing here can place a real order. v1 covers **spot** markets only, long-only, no leverage.

See [docs/ROADMAP.md](docs/ROADMAP.md) for what exists and what's next, [docs/DECISIONS.md](docs/DECISIONS.md) for why, and [docs/](docs/) for design.

## Quick start (Windows / PowerShell)

Requires **Python 3.14** (the same version as Docker and CI, D-009). Install it with `py install 3.14`.

```powershell
py -3.14 -m venv .venv
```
```powershell
.venv\Scripts\python -m pip install -c requirements-lock.txt -e ".[dev,postgres]"
```

`-c requirements-lock.txt` installs the exact tested versions.

```powershell
Copy-Item .env.example .env
```

Edit `.env` and set `OPERATOR_TOKEN` (see below).

```powershell
.venv\Scripts\alembic upgrade head
```

That creates or updates the database tables. The app refuses to start until this has run (D-010; see [docs/DATABASE.md](docs/DATABASE.md)).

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
.venv\Scripts\uvicorn tradeplat.api.main:app --host 127.0.0.1 --port 8000 --no-proxy-headers
```

Keep both flags:
- `--host 127.0.0.1`: the API has no user accounts yet and must not be reachable from other machines.
- `--no-proxy-headers`: there is no proxy in front of the API, so a request's `X-Forwarded-For` header must not be able to fake the IP address recorded in the audit log.

Then open http://localhost:8000/ (prices) or http://localhost:8000/portfolio. The list of API routes is at
http://localhost:8000/openapi.json; the interactive `/docs` pages are off because they load code from other sites.

## Pretend trades (paper only)

No real money and no exchange account. Prices come from stored market data, and every buy goes through the risk
engine, which refuses a price older than 60 seconds (measured with the exchange's time, which the download also
records). So: download (needs network access switched on, see
`python -m tradeplat.market_data.network_cli --help`), then buy within a minute.

```powershell
.venv\Scripts\python -m tradeplat.market_data.download --days 1
```
```powershell
.venv\Scripts\python -m tradeplat.paper.cli buy BTCUSDT --stop <price below> --target <price above>
```

The order fills on a **later** candle. Download again (or run the live stream), then:

```powershell
.venv\Scripts\python -m tradeplat.paper.cli update
```

Also `sell BTCUSDT`, `cancel <order id>` (waiting buys only; `status` shows the ids) and `status`. Stops and targets
are only checked when `update`, `buy`, `sell` or `cancel` runs.
The first `buy` creates the account with 10,000 pretend USDT (`--cash` changes it).

## With Docker (PostgreSQL 16)

Set `POSTGRES_PASSWORD` in `.env` first; there is no default, and Compose refuses to start without it. Then:

```powershell
docker compose up -d --wait db
```
```powershell
docker compose run --rm api alembic upgrade head
```
```powershell
docker compose up -d api
```

The API is published on `127.0.0.1:8000` only. The database has no published port.

## Continuous integration

`.github/workflows/ci.yml` runs on every push: Ruff, strict Mypy, pytest (migration tests on SQLite **and** PostgreSQL 16), `alembic check`, pip-audit, then a Docker build that runs the documented Compose startup sequence and checks `/health`. It needs no secrets.

## Endpoints

| Method | Path | Auth | Purpose |
|---|---|---|---|
| GET | `/health` | – | DB, mode, kill switch, risk config hash |
| GET | `/risk/config` | – | Current risk limits (read-only) |
| POST | `/kill-switch/engage` | – (token optional) | Stop all new trading. Body `{"reason": "..."}` |
| POST | `/kill-switch/release` | operator token | Resume. Body `{"reason": "..."}` |
| GET | `/audit` | operator token | Recent audit entries |

Operator token: set `OPERATOR_TOKEN` in `.env` (generate with `python -c "import secrets; print(secrets.token_urlsafe(32))"`), send `Authorization: Bearer <token>`. If it is blank, the protected endpoints stay locked (HTTP 503).

The audit log records who acted, decided by the server and never by the request. A request with a valid token is recorded as `local-operator`; an engage without one is recorded as `unauthenticated`, with the caller's IP address (D-012).

## Changing risk limits

Edit `config/risk.toml`, restart. The app never writes this file. The SHA-256 of the file is shown on `/health` and stored with every risk decision.

## Docs

- [Roadmap](docs/ROADMAP.md) · [Decisions](docs/DECISIONS.md)
- [Architecture](docs/ARCHITECTURE.md)
- [Database & migrations](docs/DATABASE.md)
- [Agent design](docs/AGENT_DESIGN.md)
- [Risk management](docs/RISK_MANAGEMENT.md)
- [Execution engine](docs/EXECUTION_ENGINE.md)
- [Data pipeline](docs/DATA_PIPELINE.md)
- [Security](docs/SECURITY.md)
