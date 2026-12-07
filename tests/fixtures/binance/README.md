# Binance fixtures

`recorded/<host>/*.json` are the unmodified JSON bodies of real public replies, captured once on 2026-12-07 by
`scripts/binance_probe.py` (read-only GET requests to `data-api.binance.vision` and `api.binance.com`, symbols
BTCUSDT and ETHUSDT). They contain only public market data: no headers, credentials or account information.
Re-record only on purpose, by running the probe again with `--run --save`. Tests never touch the network.

Synthetic payloads (malformed rows, edge cases) are built in code in `tests/binance_helpers.py`.
