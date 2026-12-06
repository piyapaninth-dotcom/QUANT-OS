# Execution engine (Phase 7)

> **Partly superseded (2026-12-07, docs/DECISIONS.md D-002).** v1 has no real-exchange adapter: no API keys, no `algoOrder`, no `newClientOrderId` sent anywhere. The order state machine below is kept as the starting point for the **paper exchange** (Milestone 5), minus the SUBMITTED/UNKNOWN exchange states. Binance-specific rules are historical.

## State machine

```mermaid
stateDiagram-v2
  [*] --> CREATED
  CREATED --> VALIDATED: risk approved
  CREATED --> REJECTED: risk rejected
  VALIDATED --> AWAITING_APPROVAL: needs human
  VALIDATED --> APPROVED: within autonomy
  AWAITING_APPROVAL --> APPROVED
  AWAITING_APPROVAL --> EXPIRED
  AWAITING_APPROVAL --> REJECTED
  APPROVED --> SUBMITTED: request sent
  SUBMITTED --> ACKNOWLEDGED: exchange ack
  SUBMITTED --> UNKNOWN: timeout / 503 unknown
  UNKNOWN --> ACKNOWLEDGED: reconcile found it
  UNKNOWN --> FAILED: reconcile proved absent
  SUBMITTED --> FAILED: exchange reject
  ACKNOWLEDGED --> PARTIALLY_FILLED
  ACKNOWLEDGED --> FILLED
  ACKNOWLEDGED --> CANCELED
  PARTIALLY_FILLED --> FILLED
  PARTIALLY_FILLED --> CANCELED: remainder canceled
  FILLED --> PROTECTED: stop+TP algo orders verified on exchange
  FILLED --> UNPROTECTED: protection failed (alert, retry, flatten per policy)
  UNPROTECTED --> PROTECTED
  PROTECTED --> CLOSED
```

## Rules

- `newClientOrderId` = deterministic hash of `trade_id` + leg. Resubmitting the same leg reuses the id, so Binance rejects duplicates.
- A request that times out or gets HTTP 503 "Unknown error" goes to `UNKNOWN`. The reconciler queries `GET /fapi/v1/order?origClientOrderId=` before anything is resent.
- Protective stop/TP use `POST /fapi/v1/algoOrder` (`STOP_MARKET` / `TAKE_PROFIT_MARKET`, `reduceOnly` or `closePosition`). `/fapi/v1/order` rejects conditional types since 2025-12-09.
- Position mode is read with `GET /fapi/v1/positionSide/dual` at startup and **never changed** by the app. Order params (`positionSide`) are built for whatever mode the account is in.
- Prices are rounded to `tickSize`, quantities floored to `stepSize`, `MIN_NOTIONAL.notional` checked before sending.
- Reconciliation runs on startup, after every WS reconnect, and every 60 s: exchange positions/orders vs DB. A difference raises a critical alert and blocks new entries for that symbol.
- Paper and shadow modes use the same state machine with a simulated exchange adapter.
