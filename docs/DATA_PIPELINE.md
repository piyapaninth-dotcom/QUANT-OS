# Data pipeline (Phase 2)

> **Note (2026-12-07):** written for Binance USDⓈ-M futures. v1 is spot (D-001): Milestone 2 replaced these endpoints with Binance **spot public** market data (no keys); this page is not how the code works (see API.md and D-038 to D-042). Funding/open-interest rows are out of scope for v1. The storage, gap and freshness rules still apply.

## Sources (Binance USDⓈ-M, public endpoints)

| Data | REST | WS stream (prod `/market` or `/public` route) |
|---|---|---|
| Klines | `GET /fapi/v1/klines` | `<sym>@kline_<i>` (market) |
| Mark/index price, funding | `GET /fapi/v1/premiumIndex` | `<sym>@markPrice` (market) |
| Funding history | `GET /fapi/v1/fundingRate` | – |
| Open interest | `GET /fapi/v1/openInterest` | – (poll) |
| Order book | `GET /fapi/v1/depth` | `<sym>@depth` (public) |
| Agg trades | `GET /fapi/v1/aggTrades` (48 h lookback) | `<sym>@aggTrade` (market) |
| Liquidations | – | `<sym>@forceOrder` (market) |
| Rules | `GET /fapi/v1/exchangeInfo` (PRICE_FILTER, LOT_SIZE, MARKET_LOT_SIZE, MIN_NOTIONAL) | – |
| Clock | `GET /fapi/v1/time` | – |

## Rules

- Timestamps stored as UTC ms from the exchange, not local clock. Local clock offset measured against `/fapi/v1/time` every 10 min.
- Candles keyed by `(symbol, interval, open_time)`; upserts make duplicates harmless. Only **closed** candles feed strategies.
- Gap detection: expected open_time sequence per interval; gaps trigger REST backfill. Unfillable gaps are recorded, and the symbol/interval is marked stale.
- WS: reconnect with exponential backoff + jitter; after reconnect, REST backfill since the last stored event.
- Rate limits: client tracks `X-MBX-USED-WEIGHT-1M`, slows at 80 % of 2400, stops on 429, treats 418 as a hard stop with alert.
- Freshness: every stored series has `last_update`; risk engine rejects proposals whose `data_timestamps` exceed `max_data_age_seconds`.
- Availability registry: per symbol, which series exist and when they last updated. A missing field is `None` with a reason, never a default number.
- News stored in a separate table with original URL, publish time, fetch time, and content hash for dedup.
