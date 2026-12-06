# Architecture

## Decisions

| Area | Choice | Why |
|---|---|---|
| Shape | **Modular monolith** (one Python package, one API process, one worker process) | One deploy, one DB, no network hops between risk and execution. Split out services only when load proves it. |
| Language | Python 3.12+ (dev box runs 3.15) | Quant ecosystem, async I/O, Pydantic schemas. |
| API | FastAPI + Uvicorn | Typed request/response validation, OpenAPI docs for free. |
| Schemas | Pydantic v2, `extra="forbid"` | Every agent output and trade proposal is a validated object; unknown fields are rejected. |
| DB | SQLAlchemy 2. **SQLite in dev/test**, **PostgreSQL** (+TimescaleDB for candles, Phase 2) in Docker | No Docker on the dev box today; the same models run on both. |
| Cache/coordination | None yet. Redis only when two processes need shared short-lived state. | YAGNI. |
| Money math | `decimal.Decimal` everywhere in risk/sizing/execution | Float rounding in quantities and stops is a real-money bug. |
| AI | Anthropic Claude API behind a provider interface (Phase 4) | Agents return JSON validated by Pydantic; text never reaches the exchange. |
| Frontend | Next.js + TypeScript (Phase 10) | Talks only to the FastAPI API. |
| Messaging | In-process async event bus (Phase 4) | No Kafka; persistence is the DB. |

## Layers

```mermaid
flowchart LR
  subgraph A[Data intelligence]
    MD[Binance REST/WS] --> ST[(DB: candles, funding, OI)]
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

## Trust boundaries

1. **LLM agents** see market data, news and portfolio summaries. They never see API keys and cannot call the exchange.
2. **Risk engine** (`tradeplat/trading/risk.py`) is pure deterministic code. Its config is a file loaded read-only at startup; there is no API to change it. The config hash is stored with every decision.
3. **Execution service** is a paper simulator. No code in the app loads exchange trading credentials, and no setting exists for them. It accepts only `RiskDecision(approved=True)` plans.
4. **Kill switch** state lives in the DB and is checked by the risk engine and the executor. Engaging is unauthenticated (any component may stop trading); releasing needs the operator token.

## Trading modes

`DEV`, `BACKTEST`, `PAPER`. All are simulated; default is `PAPER`. `TESTNET`, `SHADOW` and `LIVE` were removed (D-002): setting `TRADING_MODE=LIVE` fails at startup, and the risk engine raises instead of deciding if handed any non-simulated mode.

## Code layout (real directories only; new ones appear with their phase)

```
tradeplat/
  core/        config, logging, schemas (shared contracts)
  trading/     risk engine + position sizing
  api/         FastAPI app
  db.py        SQLAlchemy models + session
config/risk.toml   risk limits (human-edited, read-only to the app)
tests/
docs/
```

## Binance futures facts (checked 2026-12-06; historical, v1 uses spot public data, D-001)

- REST prod `https://fapi.binance.com`, testnet/demo `https://demo-fapi.binance.com`.
- WS prod is split into `wss://fstream.binance.com/{public|market|private}/...`; legacy `/ws` paths are gone. Demo WS `wss://demo-fstream.binance.com`.
- Conditional orders (STOP_MARKET, TAKE_PROFIT_MARKET, trailing) go through `POST /fapi/v1/algoOrder`; `/fapi/v1/order` rejects them (-4120).
- HTTP 503 "Unknown error" means order status is **unknown**: reconcile, never blind-retry.
- Limits: 2400 request weight/min per IP, 1200 orders/min per account. Watch `X-MBX-USED-WEIGHT-1M`.
- Intervals include 3m and 12h.
