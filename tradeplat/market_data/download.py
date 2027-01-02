"""Fetch and store recent BTC/ETH candles, rules and tickers:  python -m tradeplat.market_data.download

Needs PostgreSQL and access switched on (network_cli allow). Every request is checked against the database. Only
missing candles are fetched, so running it again repairs gaps. One run, then it exits; nothing repeats it.
"""
import argparse
import sys
import time
import uuid
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import TextIO

from sqlalchemy import Engine

from tradeplat.core.config import Settings
from tradeplat.core.timeframes import Timeframe
from tradeplat.db import make_sessionmaker
from tradeplat.market_data import clock_file
from tradeplat.market_data.backfill import ALLOWED_SYMBOLS, BackfillStatus, run_backfill_on
from tradeplat.market_data.backfill_plan import HARD_MAX_REQUESTS, MAX_CANDLES_PER_REQUEST
from tradeplat.market_data.closure import (
    MAX_ROUND_TRIP_MS,
    ClockMeasurementRejected,
    exchange_now_ms,
    latest_closed_open_ms,
)
from tradeplat.market_data.lease import (
    AcquireRefusal,
    Lease,
    MetadataRefused,
    acquire,
    release,
    renew,
    store_symbols_fenced,
    store_tickers_fenced,
)
from tradeplat.market_data.models import Exchange
from tradeplat.market_data.network_binance import open_binance_session
from tradeplat.market_data.network_cli import read_identity
from tradeplat.market_data.providers.base import ProviderError
from tradeplat.market_data.providers.binance.adapter import BinanceSpotAdapter, JsonGetter
from tradeplat.market_data.trusted_clock import ClockRefusal, trusted_now

DAY_MS = 86_400_000
MIN_CANDLES = 30  # so daily and weekly series get a usable history even for a short window
MAX_DAYS = 11  # 11 days of 1m candles still fit in the backfill's 16 requests
MAX_LONG_DAYS = 366  # with --timeframe, as long as the candles fit in those requests
LEASE_NAME = "market_sync"


def target(timeframe: Timeframe, now_ms: int, days: int) -> tuple[int, int]:
    """The closed candles to hold: `days` of them, at least MIN_CANDLES."""
    end = latest_closed_open_ms(timeframe, now_ms)
    if end is None:
        raise ValueError("no closed candle at this time")
    count = max(days * DAY_MS // timeframe.duration_ms, MIN_CANDLES)
    return end - (count - 1) * timeframe.duration_ms, end


def _store_details(engine: Engine, lease: Lease, adapter: BinanceSpotAdapter, out: TextIO) -> bool:
    """Trading rules and 24h tickers, for /api/v1/markets. False if any symbol's rules could not be stored."""
    rules = adapter.symbols(ALLOWED_SYMBOLS)
    for bad in rules.rejected:
        print(f"{bad.symbol} rules rejected: {bad.reason}", file=out)
    try:
        if rules.symbols:
            print(f"rules: {store_symbols_fenced(engine, lease, rules.symbols)}", file=out)
        print(f"tickers: {store_tickers_fenced(engine, lease, adapter.tickers(ALLOWED_SYMBOLS))}", file=out)
    except MetadataRefused as exc:
        print(f"refused: {exc}", file=out)
        return False
    return not rules.rejected


def download(engine: Engine, http: JsonGetter, days: int, out: TextIO, *,
             local_ms: Callable[[], int] = lambda: time.time_ns() // 1_000_000,
             clock_path: Path | None = None, timeframes: Sequence[Timeframe] = tuple(Timeframe)) -> bool:
    """One pass over every series. True only when every series is complete."""
    lease = acquire(engine, LEASE_NAME, str(uuid.uuid4()), label="download")
    if isinstance(lease, AcquireRefusal):
        print(f"refused: another market data process is running ({lease.value})", file=out)
        return False
    try:
        offset = BinanceSpotAdapter(http, local_ms=local_ms).server_time()
        first = trusted_now(local_ms(), offset, None)
        ceiling = exchange_now_ms(offset.measured_at_ms, offset)
        if isinstance(first, ClockRefusal) or ceiling is None:
            print("refused: this computer's clock and Binance's clock disagree too much", file=out)
            return False
        if clock_path is not None:
            clock_file.save(offset, clock_path)  # lets /health judge freshness for the next 10 minutes (D-039)
        now = min(first.effective_ms, ceiling - MAX_ROUND_TRIP_MS // 2)
        complete = True
        for symbol in ALLOWED_SYMBOLS:
            for timeframe in timeframes:
                start, end = target(timeframe, now, days)
                got = run_backfill_on(engine, lease, http, (Exchange.BINANCE, symbol, timeframe),
                                      target_start_ms=start, target_end_ms=end, local_ms=local_ms,
                                      max_requests=HARD_MAX_REQUESTS)
                complete &= got.status is BackfillStatus.COMPLETE
                print(f"{symbol} {timeframe.value:>3}: {got.status.value} stored={got.inserted} "
                      f"missing={got.remaining_missing} rejected={got.rejected}", file=out)
                if got.status is BackfillStatus.PROVIDER_RESTRICTED:
                    print(f"stopped: {got.provider_restriction}", file=out)
                    return False
        # last, so a recorded provider restriction has already stopped the run above
        return _store_details(engine, renew(engine, lease), BinanceSpotAdapter(http), out) and complete
    except (ProviderError, ClockMeasurementRejected) as exc:
        print(f"refused: {type(exc).__name__}: {exc}", file=out)
        return False
    finally:
        release(engine, lease)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m tradeplat.market_data.download",
                                     description="Download BTC/ETH candles and market details (Binance public data).")
    parser.add_argument("--days", type=int, default=7, help=f"1..{MAX_DAYS}; up to {MAX_LONG_DAYS} with --timeframe")
    parser.add_argument("--timeframe", choices=[t.value for t in Timeframe], help="fetch only this candle length")
    args = parser.parse_args(argv)
    timeframes = (Timeframe(args.timeframe),) if args.timeframe else tuple(Timeframe)
    longest = MAX_LONG_DAYS if args.timeframe else MAX_DAYS
    if not 1 <= args.days <= longest:
        parser.error(f"--days must be 1..{longest}")
    limit = HARD_MAX_REQUESTS * MAX_CANDLES_PER_REQUEST
    if args.timeframe and args.days * DAY_MS // timeframes[0].duration_ms > limit:
        parser.error(f"that is more than {limit} candles: use fewer days or longer candles")
    engine = make_sessionmaker(Settings().database_url).kw["bind"]
    identity = read_identity()
    if identity is None:
        print("refused: access has never been allowed here (see network_cli allow)", file=sys.stderr)
        return 2
    try:
        with open_binance_session(engine, identity) as http:
            return 0 if download(engine, http, args.days, sys.stdout, clock_path=clock_file.PATH,
                                 timeframes=timeframes) else 1
    except ProviderError as exc:
        print(f"refused: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
