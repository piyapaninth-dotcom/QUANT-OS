# Risk management

> **Note (2026-12-07):** the sizing, leverage and liquidation rules below were written for USDT-M perpetuals and are kept for the future perpetuals version. v1 is spot, long-only, no leverage (D-001); Milestone 4/5 adds the spot path (leverage fixed at 1, no liquidation).

Code: `tradeplat/trading/risk.py`, `tradeplat/trading/sizing.py`. Config: `config/risk.toml`.

## Principles

- Deterministic, no AI, no network. Input: `TradeProposal`, `PortfolioSnapshot`, `MarketSnapshot`, kill-switch flag, now. Output: `RiskDecision` with every violated rule listed (not only the first).
- The engine never enlarges or silently shrinks a proposal. If `proposed_position_size` is above the risk-budget size, the proposal is **rejected**.
- Unknown contract types are rejected (only `USDT_M_PERPETUAL` is supported).
- Config is loaded once, frozen, and its SHA-256 is stored on every decision. Changing limits = edit the file + restart + (later) a human approval record. No endpoint, agent or self-improvement path can write it.

## Position sizing (linear USDT-M)

Loss per contract unit if the stop is hit:

```
per_unit_loss = |entry - stop| + entry*taker_fee + stop*taker_fee + entry*slippage
max_qty      = (equity * max_risk_per_trade_pct/100) / per_unit_loss
qty          = floor_to_step(max_qty)
```

Leverage is **not** in this formula: leverage changes margin, not the loss from a price move. Leverage only affects margin required (`notional / leverage`) and liquidation distance.

## Checks (all run; all failures reported)

| # | Rule | Config key |
|---|---|---|
| 1 | Position notional ≤ % equity | `max_position_notional_pct` |
| 2 | Total exposure after trade ≤ % equity | `max_total_exposure_pct` |
| 3 | Leverage ≤ max | `max_leverage` |
| 4 | Size ≤ risk-budget size (loss per trade) | `max_risk_per_trade_pct` |
| 5 | Daily loss (realized + unrealized) not breached | `max_daily_loss_pct` |
| 6 | Weekly loss not breached | `max_weekly_loss_pct` |
| 7 | Drawdown from peak not breached | `max_drawdown_pct` |
| 8 | Concurrent positions < max | `max_concurrent_positions` |
| 9 | Symbol concentration | `max_symbol_concentration_pct` |
| 10 | Correlated group exposure | `max_correlated_exposure_pct`, `correlation_groups` |
| 11 | Single order notional | `max_order_notional_usdt` |
| 12 | 24h quote volume | `min_24h_quote_volume_usdt` |
| 13 | Spread | `max_spread_bps` |
| 14 | Data freshness (price required) | `max_data_age_seconds.*` |
| 15 | Stop on the right side of entry, TP on the other | – |
| 16 | Margin available | – |
| 17 | Liquidation distance ≥ buffer × stop distance | `min_liquidation_buffer` |
| 18 | Duplicate trade_id / same symbol+direction already open | – |
| 19 | Kill switch engaged → reject everything | – |
| + | Exchange filters: minQty, maxQty, minNotional | from exchangeInfo |
| + | Mode not in `DEV/BACKTEST/PAPER` → engine raises, no decision produced (D-002) | – |

Liquidation price is an isolated-margin approximation (`entry*(1 ∓ 1/L ± mmr)`). Phase 7 replaces it with the exchange-reported liquidation price for open positions.

## Kill switch

Stored in DB (`system_state`). Engage: `POST /kill-switch/engage` (no auth: anyone may stop trading). Release: `POST /kill-switch/release` with operator bearer token. While engaged: risk engine rejects all new proposals; executor (Phase 7) cancels open **entry** orders and keeps reduce-only protective orders; reconciler runs; operator is alerted. Positions are not blindly closed.

## Defaults

`config/risk.toml` ships with conservative development values. They are not advice. There is no live trading (D-002).
