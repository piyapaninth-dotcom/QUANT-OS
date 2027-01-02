# HTTP API

The sections after the route list describe the read-only market-data routes. Their fields were checked at `3b73cc0` against the response models in `tradeplat/market_data/candle_api.py`, `markets_api.py` and `health.py`. These routes only read the database. They never call an exchange, never write, and are open (no token); see SECURITY.md for the deployment limits.

## All routes

| Method | Path | Operator token |
|---|---|---|
| GET | `/`, `/markets`, `/portfolio`, `/risk`, `/research`, `/lab`, `/overview`, `/settings`, `/static/...` | no |
| GET | `/health`, `/risk/config` | no |
| GET | `/api/v1/candles`, `/api/v1/markets`, `/api/v1/ai/report`, `/api/v1/backtest`, `/api/v1/system/status` | no |
| POST | `/paper/orders` | yes (pretend market buy, D-049) |
| POST | `/paper/sell` | yes (sell the whole pretend holding, D-049) |
| POST | `/kill-switch/engage` | optional (only changes the name in the audit log) |
| POST | `/kill-switch/release` | yes |
| GET | `/paper/orders`, `/paper/orders/{order_id}`, `/paper/trades`, `/paper/reconciliation` | yes |
| GET | `/paper/portfolio`, `/paper/risk`, `/paper/drawdown?timeframe=1d`, `/paper/correlation` | yes |
| GET | `/audit` | yes |

There is no route that places, changes or cancels an order. Common refusals: 400 (unknown host name), 403 (a write
from another website), 413 (body over 16 KB), 401 / 429 / 503 (wrong token / too many wrong tokens / no token
configured). `/paper` routes also answer 404 (no paper account yet), 409 (the journal cannot be trusted or changed
while being read) and 503 (paper config missing). Field lists for these are in `/openapi.json` and the code.

Prices, quantities and volumes are JSON **strings** holding exact decimals (`PlainDecimal`), never floats. Times are UTC milliseconds (`*_ms`) or ISO-8601 UTC (`fetched_at`).

## GET /health

Top-level keys: `status` ("ok" or "degraded"), `db`, `mode`, `live_trading_enabled` (always false), `kill_switch`, `risk_config_sha256`, `time`, `market_data`. The `market_data` section is additive and never changes `status` or the HTTP code.

- `market_data.checked` is true when the database could be read; otherwise `{checked: false, reason: "DATABASE_UNAVAILABLE", completeness}`.
- When checked: `trusted_time`, `trusted_time_reason`, `summary`, `series` and `completeness`. `series` lists the sixteen configured series (`HEALTH_SERIES` in `health.py`: BTCUSDT and ETHUSDT on Binance, eight timeframes each).
- Each series entry has `exchange`, `symbol`, `timeframe`, `storage_consistency`, `latest_stored_open_ms`, `expected_open_ms`, `lag_candles`, `lag_ms`, `last_sync_success_at` (informational only), `state` and `reason`.
- `state` is FRESH, STALE, MISSING or UNKNOWN. **The default application has no trusted exchange-time supplier, so every series is UNKNOWN.** UNKNOWN must not be read as healthy.
- A storage inconsistency makes that series UNKNOWN (`STORAGE_<value>`), never FRESH.
- Each series reports `missing_recent`: holes among its last 500 candles. A series that would be FRESH but has one is UNKNOWN (`RECENT_GAPS`). `completeness` is `{checked: true, window_candles: 500}` (`{checked: false}`, both with a note, when the database could not be read); older history is not measured.

## GET / (price chart page)

A read-only page that draws the last 500 stored candles (BTC and ETH, eight timeframes) from the two routes below.
It contacts no one else: the chart library (TradingView Lightweight Charts 5.4.0, Apache-2.0) is served from
`/static/`. It re-reads them every 5 seconds, so
it moves only while the live command (or a download) is storing new closed candles; a forming candle is not shown.

## GET /api/v1/backtest

`symbol` and `timeframe` as for candles. Runs trend following with its default settings on the newest unbroken run of
stored candles (200 needed, the newest 3000 used; 3000 take about a minute), 70% earlier and 30% later, with pretend money. Nothing is saved and no
order is placed. One test at a time (429 otherwise); 409 with a reason when no test can be made.

## GET /api/v1/ai/report

`?symbol=BTCUSDT&timeframe=1h`: the research summary of D-044, computed on request from stored candles and shown under the chart. Returns `verified_facts`, `bullish_factors`, `bearish_factors`, `data_references`, `unverified_market_regime`, `unverified_commentary`, `data_until`, `generated_at`. Errors: 400 and 503 as for candles; 409 `NO_REPORT` if there is nothing to report on. Read-only. `facts_only=true` (used by the chart) never calls a paid provider. With `AI_PROVIDER=fake` (the default) it is open and free. With `AI_PROVIDER=claude` it needs the operator token (`Authorization: Bearer ...`) and answers 429 after 20 reports in 24 hours (counted in memory).

## GET /api/v1/candles

Stored candles only.

| Parameter | Rule |
|---|---|
| `exchange` | required, a supported exchange value |
| `symbol` | required, 2-20 characters of A-Z and 0-9 |
| `timeframe` | required, one of the eight supported values (1m, 5m, 15m, 30m, 1h, 4h, 1d, 1w) |
| `start_ms` | required, aligned to the timeframe grid, inclusive |
| `end_ms` | optional, aligned, inclusive, not before `start_ms` |
| `limit` | optional integer 1-1000, default 500 |
| `after` | optional cursor: the `next_after_open_time_ms` of the previous page; **exclusive** (keyset) |

Order is ascending `open_time_ms`. Response (`CandlePage`): `exchange`, `symbol`, `timeframe`, `start_ms`, `end_ms`, `candles`, `count`, `has_more`, `next_after_open_time_ms` (null on the last page), `gaps_within_page`, `completeness`, `freshness`.

Each candle: `open_time_ms`, `open`, `high`, `low`, `close`, `volume`, `quote_volume` (nullable), `trade_count` (nullable), `provider_close_time_ms` (nullable), `source`, `fetched_at` (provenance, not exchange time), `revision`, `corrected` (true when revision > 1; a corrected candle carries its latest audited values).

- `gaps_within_page` covers only first-to-last candle of that page: `scope`, `missing_slots` (exact), `gaps` (at most 100 entries of `first_open_ms`, `last_open_ms`, `count`), `truncated`.
- `completeness` is `{checked: false}` (with a note) and `freshness` is `{evaluated: false}`: a page proves nothing about the rest of the range or about how recent the data is.
- There is **no snapshot guarantee across requests**: candles can change between pages.
- Errors: HTTP 400 `{"error": CODE, "detail": text}` for INVALID_EXCHANGE, INVALID_SYMBOL, INVALID_TIMEFRAME, MISSING_START, UNALIGNED_TIME, RANGE_INVERTED, LIMIT_OUT_OF_RANGE, INVALID_CURSOR; HTTP 503 for DATABASE_UNAVAILABLE and READ_INVARIANT_VIOLATED (the database answered in a way the reader cannot trust).

## GET /api/v1/markets

Markets discovered from stored candles or `sync_state` rows only (a symbol with only stored rules or a ticker is not listed).

| Parameter | Rule |
|---|---|
| `limit` | optional integer 1-200, default 100 |
| `after` | optional keyset cursor `exchange:SYMBOL`, exclusive |

Response (`MarketsPage`): `markets`, `count`, `has_more`, `next_cursor`, `note`. Each market: `exchange`, `symbol`, `timeframes`, `rules`, `ticker`.

- `timeframes[]`: `timeframe`, `latest_stored_open_ms` (null when only a `sync_state` row exists), `sync_state_present` (says nothing about freshness or completeness).
- `rules` (null when none stored): `base_asset`, `quote_asset`, `is_trading` (as last stored, at `fetched_at`), `tick_size`, `step_size`, `min_qty`, `max_qty`, `min_notional`, `source`, `fetched_at`. Not an order approval.
- `ticker` (null when none stored): `last_price`, `bid`, `ask` (nullable, informational top-of-book values, not executable quotes), `volume_24h`, `quote_volume_24h`, `price_change_pct_24h`, `exchange_time_ms` (the END of the exchange's 24h window, not the request time), `source`, `fetched_at`, `freshness`. **`freshness` is always `"NOT_EVALUATED"`.**
- A page is read in one REPEATABLE READ read-only transaction on PostgreSQL. SQLite gives no such snapshot. Across pages there is never a snapshot guarantee. Ordering was checked for PostgreSQL compatibility in CI.
- Errors: as for candles (INVALID_CURSOR, LIMIT_OUT_OF_RANGE, 503 codes).

Rules and tickers are written by the `download` command (D-041); until it has run, `rules` and `ticker` are null.

## CoinGecko metadata is not part of the HTTP API (D-033)

The CoinGecko-style adapter in `tradeplat/market_data/providers/coingecko/` is an internal offline library. There is no CoinGecko route, `/api/v1/markets` serves no CoinGecko data, and no market capitalisation is mixed into Binance ticker fields. Nothing fetches metadata automatically and the code cannot reach the real CoinGecko. Its `synthetic_*` request parameters are test inventions, not CoinGecko's API.

## Stream recovery is not part of the HTTP API (D-034)

There is no public WebSocket endpoint and no streaming or live-subscription API. `python -m tradeplat.market_data.live` is a command-line client of Binance's public stream (D-040). The served API takes trusted time from the last clock measurement saved by the download or the live command (D-039); without a recent one `/health` freshness stays UNKNOWN. `/api/v1/candles` serves stored REST-authoritative candles and `/api/v1/markets` stays read-only. Existing contracts are unchanged.

## POST /paper/orders

Body: `symbol`, `stop`, `target`, optional `qty` (all amounts as plain decimal text) and `request_id` (8 to 40 letters,
digits or `-`). Answers `{"accepted": bool, "messages": [...]}`; `accepted` false means the risk rules or a stop
refused it. A repeated `request_id` places nothing: the same order answers with the first outcome, a different order under the
same id is 409. 409 with a reason when it cannot be tried (no trusted
time, no stored price, stop/price/target out of order, emergency stop). It fills only on a later candle after
the live stream or `paper.cli update` takes that candle. On a 503 or no answer, send the same `request_id` again.

## POST /paper/sell

Body: `symbol` and `request_id`. Sells the whole holding at market; its stop, target and any waiting buy are cancelled
at once, and the sell fills only on a later candle (live stream or `paper.cli update`). Allowed during an emergency stop, like the
command. The same `request_id` sells once; with another symbol it is 409. While a sell is waiting, another request
places nothing and says so. 409 also when there is no holding or no trusted time. On a 503 or no answer, send the same
`request_id` again.
Until it fills the holding has no stop loss. It never expires and a partial fill carries on with later candles. If it
has not filled and the live stream is off, download prices and run `paper.cli update`; `paper.cli status` lists it under waiting orders. A sell that
fails to save leaves the stop and target in place.
