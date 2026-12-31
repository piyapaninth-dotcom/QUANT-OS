# Risk management

Code: `tradeplat/trading/risk.py`, `tradeplat/trading/sizing.py`. Config: `config/risk.toml`.
Scope: **spot, long-only, no leverage, paper trading only** (docs/DECISIONS.md D-002, D-011).

## Principles

- Deterministic: no AI, no network. Input: `TradeProposal`, `PortfolioSnapshot`, `MarketSnapshot`, kill-switch flag, current time. Output: a `RiskDecision` listing **every** violated rule, not only the first.
- The engine never enlarges or silently shrinks a proposal. If `proposed_position_size` is above the risk-budget size, the proposal is **rejected**.
- The engine does not trust its input. Spot-only and long-only are enforced by the schema **and** re-checked by the engine.
- Outside a simulated mode (`DEV`, `BACKTEST`, `PAPER`), the engine raises an error and produces no decision at all (D-002). Callers treat an error as a rejection.
- The config is loaded once at startup, frozen, and its SHA-256 is stored with every decision. To change limits: edit the file and restart. No endpoint, agent or self-improvement path can write it.

## Position sizing (spot, long)

Worst-case loss per unit bought, if the stop is hit:

```
per_unit_loss = (entry - stop) + entry*taker_fee + stop*taker_fee + entry*slippage
max_qty       = floor_to_step( equity * max_risk_per_trade_pct/100 / per_unit_loss )
cash_required = qty * entry * (1 + taker_fee + slippage)
```

Worked example (the numbers in `tests/conftest.py`):
- Equity 10,000 USDT and risk 0.5%, so the budget is 50 USDT.
- Entry 100,000, stop 99,000, fee 0.1%, slippage 5 bps.
- `per_unit_loss` = 1,000 + 100 + 99 + 50 = **1,249**.
- `max_qty` = 50 / 1,249, floored to 0.001, = **0.040 BTC**.

The fee assumption `taker_fee_rate = 0.001` is Binance's standard spot taker fee (0.1%) with no discounts applied. That is deliberately conservative.

## Checks (all run; all failures reported)

| # | Rule | Violation | Config key |
|---|---|---|---|
| 1 | Kill switch engaged → reject everything | `kill_switch_engaged` | – |
| 2 | Market snapshot is for the proposal's symbol | `market_snapshot_symbol_mismatch` | – |
| 3 | Market type is SPOT | `unsupported_market_type` | – |
| 4 | Direction is LONG (no short selling) | `short_selling_not_allowed` | – |
| 5 | trade_id not seen before | `duplicate_trade_id` | – |
| 6 | Symbol not already held | `symbol_already_held` | – |
| 7 | Price timestamp present | `missing_price_timestamp` | – |
| 8 | Data not stale and not from the future | `stale_data:*`, `future_timestamp:*` | `max_data_age_seconds.*` |
| 9 | Book not crossed, spread ≤ max | `crossed_book`, `spread_too_wide` | `max_spread_bps` |
| 10 | 24h quote volume ≥ min | `insufficient_24h_volume` | `min_24h_quote_volume_usdt` |
| 11 | Size ≤ risk-budget size (loss per trade) | `size_exceeds_risk_budget` | `max_risk_per_trade_pct` |
| 12 | Exchange filters: step, tick, minQty, maxQty, minNotional | `quantity_not_multiple_of_step`, … | from exchange rules |
| 13 | Single order notional ≤ max | `order_notional_too_large` | `max_order_notional_usdt` |
| 14 | Cash for notional + fee + slippage available | `insufficient_cash` | – |
| 15 | Position notional ≤ % equity | `position_notional_too_large` | `max_position_notional_pct` |
| 16 | Total exposure after trade ≤ % equity | `total_exposure_too_large` | `max_total_exposure_pct` |
| 17 | Concurrent positions < max | `max_concurrent_positions` | `max_concurrent_positions` |
| 18 | Symbol concentration | `symbol_concentration_too_high` | `max_symbol_concentration_pct` |
| 19 | Correlated group exposure | `correlated_exposure_too_high` | `max_correlated_exposure_pct`, `correlation_groups` |
| 20 | Daily loss (realized + unrealized) not breached | `daily_loss_limit_reached` | `max_daily_loss_pct` |
| 21 | Weekly loss not breached | `weekly_loss_limit_reached` | `max_weekly_loss_pct` |
| 22 | Drawdown from peak not breached | `max_drawdown_reached` | `max_drawdown_pct` |
| schema | Stop < entry < take-profit; supporting evidence and invalidation conditions present | validation error | – |

**Removed with perpetual futures (D-011):** the leverage limit, the margin check and the liquidation-distance check. Spot has no leverage and can't be liquidated. The margin check became the stricter cash check (#14), which also counts fees and slippage.

## Kill switch

Stored in the database (`system_state`).
- **Engage:** `POST /kill-switch/engage`. No auth needed: anyone may stop trading.
- **Release:** `POST /kill-switch/release`, with the operator bearer token.
- **Audit:** every change is recorded with a server-decided identity, `local-operator` or `unauthenticated` (D-012).
- **While engaged:** the risk engine rejects all new proposals, and the paper commands cancel waiting buys. Positions are not closed blindly: their stops and targets stay.
- **After a release:** a buy placed before the stop stays void. The stop notes how far the paper journal had got, and the next paper command cancels every waiting buy up to there, before it reads a candle. Place it again if you still want it. The cancellation is written when that command runs, so `status` still lists the buy until then. A stop recorded before notes carried the entry number is compared by time instead.

## Defaults

`config/risk.toml` ships with conservative development values. They are not advice. There is no live trading (D-002).
