# Architecture

## Decisions

Choices marked *planned* have no code yet.

| Area | Choice | Why |
|---|---|---|
| Shape | **Modular monolith** (one Python package, one API process; market data and paper trading run as local commands; a worker process is *planned*) | One deploy, one DB, no network hops between risk and execution. Split out services only when load proves it. |
| Language | Python 3.14 everywhere: venv, Docker, CI (D-009) | Quant ecosystem, async I/O, Pydantic schemas. |
| API | FastAPI + Uvicorn | Typed request/response validation, OpenAPI docs for free. |
| Schemas | Pydantic v2, `extra="forbid"` | Every agent output and trade proposal is a validated object; unknown fields are rejected. |
| DB | SQLAlchemy 2 + Alembic migrations (explicit, D-010). **SQLite in dev/test**, **PostgreSQL 16** in Docker and CI | The same models and migrations run on both. See DATABASE.md. |
| Cache/coordination | None yet. Redis only when two processes need shared short-lived state. | YAGNI. |
| Money math | `decimal.Decimal` everywhere in risk/sizing/execution | Float rounding in quantities and stops is a real-money bug. |
| AI | A provider interface with only a pretend, offline provider (D-044). A real provider is *planned*. | Reports are validated by Pydantic; AI output never reaches the exchange. |
| Frontend | Two plain HTML pages served by the API (D-047, D-048). Next.js is *planned*. | Talks only to the FastAPI API. |
| Messaging | None. An in-process event bus is *planned* if needed. | No Kafka; persistence is the DB. |

## Layers (target design)

The picture shows where the project is heading. News, the AI agents, the skeptic, the approval service and the
self-improvement agent do not exist.

```mermaid
flowchart LR
  subgraph A[Data intelligence]
    MD[Binance spot public REST/WS] --> ST[(DB: candles, tickers)]
    NW[News / macro providers] --> NS[(DB: news, events)]
  end
  subgraph B[AI research]
    AG[Research agents] --> OR[Orchestrator]
    SK[Skeptic] --> OR
    STRAT[Deterministic strategies] --> OR
  end
  subgraph C[Decision & risk]
    OR -->|TradeProposal JSON| RE[Deterministic risk engine]
    RE -->|needs approval| AP[Approval service]
  end
  subgraph D[Execution]
    RE -->|approved plan| EX[Paper execution service]
    AP --> EX
    EX --> BX[Paper exchange simulator]
    EX --> REC[Reconciler]
  end
  subgraph E[Learning & observability]
    J[(Trade journal)] --> SI[Self-improvement agent]
    SI -->|proposals only| SL[Strategy lab / backtests]
  end
  ST --> AG
  NS --> AG
  ST --> STRAT
  EX --> J
```

## Network access path (M2-C8, D-035)

```
compiled policy -> authorization repositories -> capability request gate -> scoped network session -> Transport (real HTTPS only for the Binance public-data policy, D-038)
```

- The **compiled policy** (`network_capabilities.py`) describes one capability: hosts, endpoints, limits. It is configuration, not permission.
- The **authorization repositories** (`network_authorization_repository.py`, `network_deployment_repository.py`, `network_policy_repository.py`) write deployment identities, policy snapshots, authorization epochs and revocations (migration 0007). Nothing in the application calls the activation or revocation methods.
- The pure **verification contract** (`network_permission_contract.py`, `network_authorization_contract.py`) returns evidence, never permission.
- The **capability request gate** (`network_request_gate.py`) re-reads the facts under the provider row lock on every attempt, writes the liveness marker, records restrictions and finishes the marker. The marker is not authorization.
- The **scoped network session** (`network_session.py`, pure state machine in `network_session_state.py`) owns one gate and one transport and performs cleanup exactly once, on the request thread when a request is running.
- The **Transport** is the existing HTTP client. A caller may pass only `httpx.MockTransport`; it builds a real one only behind a binding seal from the gate (D-038, used by `network_binance.py`). It keeps its own in-process 418 ban memory.
- The **factory** (`network_factory.py`) validates a configuration and `open_real_session()` always refuses. No real session can be built.

The `download` and `live` commands use this path (D-038, D-040); the API does not. Everything is off until
`network_cli allow` switches it on, for at most 24 hours. See D-035 for the guarantees and the limits.

## Trust boundaries

1. **LLM agents** see market data, news and portfolio summaries. They never see API keys and cannot call the exchange.
2. **Risk engine** (`tradeplat/trading/risk.py`) is pure deterministic code. Its config is a file loaded read-only at startup; there is no API to change it. The config hash is stored with every decision.
3. **Execution service** is a paper simulator. No code in the app loads exchange trading credentials, and no setting exists for them. It accepts only `RiskDecision(approved=True)` plans.
4. **Kill switch** state lives in the DB and is checked by the risk engine and the executor. Engaging is unauthenticated (any component may stop trading); releasing needs the operator token.
5. **Network capability gate** (D-035): permission to send comes only from database authorization state verified on every attempt; the session marker is liveness. The only real paths are Binance public REST (D-038) and its notification stream (`live.py`, D-040). The stream writes nothing itself; candles, symbol rules and tickers are stored from REST replies. The lock does not make check and send atomic, and a restored database can rewind this state.

## Trading modes

`DEV`, `BACKTEST`, `PAPER`. All are simulated; default is `PAPER`. `TESTNET`, `SHADOW` and `LIVE` were removed (D-002): setting `TRADING_MODE=LIVE` fails at startup, and the risk engine raises instead of deciding if handed any non-simulated mode.

## Code layout (real directories only; new ones appear with their phase)

```
tradeplat/
  core/         config, logging, schemas (shared contracts)
  market_data/  providers, storage, validation, network permission, download and live commands
  analytics/    indicators, market structure, volume, volatility
  strategies/   four research strategies, scoring, explanations
  signals/      signal history storage (PostgreSQL)
  trading/      risk engine + position sizing
  paper/        pretend exchange, journal, rebuild, portfolio numbers, `paper.cli`
  backtest/     offline backtesting
  ai/           research summary (pretend provider)
  api/          FastAPI app and the three web pages
  db.py         SQLAlchemy models, session, schema-version check
  backup.py     save and check backups
migrations/        Alembic migration scripts (alembic.ini at the root)
config/            risk.toml and paper.toml (human-edited, read-only to the app)
tests/
docs/
.github/workflows/ci.yml
```

Market scope: spot only, long-only (D-011). The Binance futures notes that used to be here were removed with the futures code; they are in Git history (commit `2e53e3e`).
