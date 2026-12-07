"""MANUAL probe of Binance's public Spot market-data endpoints (Milestone 2.2). Never run by tests or CI.

    python scripts/binance_probe.py --run [--host data-api|api|both] [--save DIR]

It makes a handful of read-only HTTPS GET requests (about 6 per host) through the same locked-down transport the
adapter uses, so it can only reach the four approved public paths. No credentials, no private endpoints. The hosts
are probed independently and there is no failover between them. On HTTP 418 or 451 the host is abandoned at once.

It prints a JSON summary (status, latency, used weight, structural observations) and, with --save, writes the
sanitized reply bodies (public market data only, no headers) as fixtures.
"""
import argparse
import json
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from tradeplat.core.timeframes import Timeframe
from tradeplat.market_data.closure import latest_closed_open_ms
from tradeplat.market_data.providers.base import GeoRestricted, ProviderBanned, ProviderError
from tradeplat.market_data.providers.binance import endpoints, parsing
from tradeplat.market_data.providers.binance.adapter import BinanceSpotAdapter, make_transport
from tradeplat.market_data.providers.binance.intervals import to_binance

HOSTS = {"data-api": "https://data-api.binance.vision", "api": "https://api.binance.com"}
SYMBOLS = ["BTCUSDT", "ETHUSDT"]
PAUSE_S = 1.0  # a polite gap between probe requests


def _probe_host(base_url: str, save_dir: Path | None) -> dict[str, Any]:
    report: dict[str, Any] = {"base_url": base_url, "calls": {}}
    now_utc = lambda: datetime.now(UTC)  # noqa: E731
    transport = make_transport(base_url)
    adapter = BinanceSpotAdapter(transport)

    def record(name: str, path: str, params: dict[str, str | int] | None) -> Any:
        started = time.monotonic()
        try:
            reply = transport.get_json(path, params)
        except (GeoRestricted, ProviderBanned) as exc:
            report["calls"][name] = {"ok": False, "error": type(exc).__name__, "detail": str(exc)}
            raise
        except ProviderError as exc:
            report["calls"][name] = {"ok": False, "error": type(exc).__name__, "detail": str(exc)[:200]}
            return None
        finally:
            time.sleep(PAUSE_S)
        report["calls"][name] = {"ok": True, "status": reply.status, "seconds": round(time.monotonic() - started, 3),
                                 "used_weight_1m": reply.used_weight_1m}
        if save_dir is not None:
            save_dir.mkdir(parents=True, exist_ok=True)
            (save_dir / f"{name}.json").write_text(json.dumps(reply.data, indent=1, sort_keys=True) + "\n")
        return reply.data

    try:
        try:
            offset = adapter.server_time()
            report["calls"]["time_measured"] = {"offset_ms": offset.offset_ms, "suspicious": offset.is_suspicious}
        except (GeoRestricted, ProviderBanned):
            raise
        except (ProviderError, ValueError) as exc:
            report["calls"]["time_measured"] = {"ok": False, "error": type(exc).__name__, "detail": str(exc)[:200]}
        time.sleep(PAUSE_S)
        data = record("time", endpoints.TIME, None)
        if isinstance(data, dict):
            report["calls"]["time"]["keys"] = sorted(data)

        data = record("exchangeInfo", endpoints.EXCHANGE_INFO, {"symbols": json.dumps(SYMBOLS, separators=(",", ":"))})
        if data is not None:
            result = parsing.parse_exchange_info(data, requested=SYMBOLS, fetched_at=now_utc())
            first = data["symbols"][0]
            report["calls"]["exchangeInfo"].update(
                top_level_keys=sorted(data), symbol_keys=sorted(first),
                filter_types=sorted(f["filterType"] for f in first["filters"]),
                rate_limits=data.get("rateLimits"), parsed=len(result.symbols),
                rejected=[r.reason for r in result.rejected],
                sample={s.symbol: {"tick": str(s.tick_size), "step": str(s.step_size),
                                   "min_notional": str(s.min_notional), "is_trading": s.is_trading}
                        for s in result.symbols})

        now_ms = time.time_ns() // 1_000_000
        for tf, count in ((Timeframe.H1, 4), (Timeframe.D1, 3), (Timeframe.W1, 3)):
            end = latest_closed_open_ms(tf, now_ms)
            if end is None:
                raise RuntimeError("no closed candle yet: is the local clock far in the past?")
            start = end - (count - 1) * tf.duration_ms
            name = f"klines_{tf.value}"
            data = record(name, endpoints.KLINES, {"symbol": "BTCUSDT", "interval": to_binance(tf), "startTime": start,
                                                   "endTime": end, "limit": endpoints.KLINE_LIMIT})
            if data is not None:
                candles = parsing.parse_klines(data, symbol="BTCUSDT", timeframe=tf, fetched_at=now_utc())
                opens = [c.open_time_ms for c in candles]
                report["calls"][name].update(
                    requested_start=start, requested_end=end, rows=len(data), row_fields=sorted({len(r) for r in data}),
                    all_on_grid=all(tf.is_aligned(o) for o in opens), first_open=opens[0] if opens else None,
                    last_open=opens[-1] if opens else None, end_inclusive_on_open_time=bool(opens) and opens[-1] == end,
                    close_time_is_open_plus_duration_minus_1=all(
                        c.provider_close_time_ms == c.open_time_ms + tf.duration_ms - 1 for c in candles))

        data = record("ticker24hr", endpoints.TICKER_24H, {"symbols": json.dumps(SYMBOLS, separators=(",", ":"))})
        if data is not None:
            tickers = parsing.parse_tickers(data, requested=SYMBOLS, fetched_at=now_utc())
            report["calls"]["ticker24hr"].update(
                items=len(data), item_keys=sorted(data[0]), parsed=len(tickers),
                bid_ask_present=all(t.bid is not None and t.ask is not None for t in tickers))
    except (GeoRestricted, ProviderBanned) as exc:
        report["abandoned"] = f"{type(exc).__name__}: host not probed further"
    finally:
        transport.close()
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--run", action="store_true", help="required: confirms you want real network requests")
    parser.add_argument("--host", choices=["data-api", "api", "both"], default="both")
    parser.add_argument("--save", type=Path, help="directory for sanitized fixtures (one sub-folder per host)")
    args = parser.parse_args(argv)
    if not args.run:
        parser.print_usage(sys.stderr)
        print("refusing to make network requests without --run", file=sys.stderr)
        return 2
    names = list(HOSTS) if args.host == "both" else [args.host]
    reports = {name: _probe_host(HOSTS[name], args.save / name if args.save else None) for name in names}
    print(json.dumps(reports, indent=1, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
