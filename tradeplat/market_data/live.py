"""Keep BTC and ETH candles up to date from Binance's public stream:  python -m tradeplat.market_data.live

Needs PostgreSQL and both accesses switched on (network_cli allow --stream). Ctrl+C stops it.

The stream is only a doorbell (D-034): a "candle closed" message makes the existing fenced backfill fetch that candle
over REST. After every (re)connection all series are reconciled, so nothing missed while away stays missing. One
thread. It stops for good on a lost permission, a provider restriction, a lost lease or too many failed reconnections;
it does not restart itself.
"""
import argparse
import json
import sys
import time
import uuid
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from typing import Any, TextIO

from sqlalchemy import Engine
from websockets.exceptions import InvalidStatus, WebSocketException

from tradeplat.core.config import Settings, load_risk_config
from tradeplat.core.timeframes import Timeframe
from tradeplat.db import make_sessionmaker
from tradeplat.market_data import clock_file
from tradeplat.market_data.backfill import ALLOWED_SYMBOLS, BackfillStatus, run_backfill_on
from tradeplat.market_data.backfill_plan import HARD_MAX_REQUESTS, InvalidBackfillInput
from tradeplat.market_data.closure import MAX_ROUND_TRIP_MS, ClockMeasurementRejected
from tradeplat.market_data.download import LEASE_NAME, MAX_DAYS, target
from tradeplat.market_data.lease import (
    AcquireRefusal,
    CommitOutcomeUnknown,
    Lease,
    LeaseLost,
    MetadataRefused,
    acquire,
    release,
    renew,
    store_tickers_fenced,
)
from tradeplat.market_data.models import Exchange
from tradeplat.market_data.network_binance import open_binance_session, open_binance_stream_permit
from tradeplat.market_data.network_cli import read_identity
from tradeplat.market_data.network_session import StreamPermit
from tradeplat.market_data.providers.base import (
    GateOutcome,
    ProviderError,
    ProviderUnavailable,
    RestrictionKind,
    classify_retry_after,
)
from tradeplat.market_data.providers.binance.adapter import BinanceSpotAdapter, JsonGetter
from tradeplat.market_data.stream_integration import backfill_result
from tradeplat.market_data.stream_messages import MAX_MESSAGE_BYTES, NoticeError, parse_kline_notice
from tradeplat.market_data.stream_recovery import (
    Action,
    ClockRefused,
    Connected,
    Disconnected,
    Event,
    Notice,
    Phase,
    RecoveryConfig,
    RunBackfill,
    Start,
    State,
    Subscribed,
    Wait,
    initial_state,
    step,
    target_range,
)
from tradeplat.market_data.trusted_clock import ClockRefusal, TrustedNow, trusted_now
from tradeplat.paper.cli import auto_update
from tradeplat.paper.paper_config import load_paper_config

PERMIT_EVERY_S = 10.0  # permission is re-checked and the lease renewed this often
CLOCK_EVERY_S = 20.0  # also keeps the REST session's marker alive (it lives 60 s)
TICKER_EVERY_S = 10.0  # a buy refuses a price over 60 s old
SETTLE_MS = 5_000  # wait after a "closed" message before asking REST for that candle
_STATUS = {429: RestrictionKind.RATE_LIMIT, 418: RestrictionKind.BAN, 451: RestrictionKind.GEO}


class _Stop(Exception):
    pass


def stream_name(symbol: str, timeframe: Timeframe) -> str:
    return f"{symbol.lower()}@kline_{timeframe.value}"


class _Series:
    def __init__(self, symbol: str, timeframe: Timeframe, now_ms: int, days: int) -> None:
        start, end = target(timeframe, now_ms, days)
        self.config = RecoveryConfig(
            exchange=Exchange.BINANCE, symbol=symbol, timeframe=timeframe, history_start_ms=start,
            window_slots=(end - start) // timeframe.duration_ms + 1, max_requests=HARD_MAX_REQUESTS,
            reconnect_budget=10, recovery_attempts=5, backoff_ms=(1_000, 2_000, 5_000, 15_000, 60_000),
            settle_ms=SETTLE_MS)
        self.state: State = initial_state(self.config)
        self.pending: RunBackfill | None = None
        self.due = 0.0  # monotonic seconds

    def feed(self, event: Event, now_s: float) -> tuple[Action, ...]:
        self.state, actions = step(self.config, self.state, event)
        wait = 0.0
        for action in actions:
            if isinstance(action, Wait):
                wait = action.delay_ms / 1000
            elif isinstance(action, RunBackfill):
                self.pending, self.due = action, now_s + wait
        return actions


class _Runtime:
    def __init__(self, engine: Engine, http: JsonGetter, permit: StreamPermit, days: int, out: TextIO,
                 local_ms: Callable[[], int], monotonic: Callable[[], float], sleep: Callable[[float], None],
                 clock_path: Any, lease: Lease, after_candles: Callable[[int], None] | None = None) -> None:
        self.lease = lease
        self.after_candles, self.new_candles = after_candles, False
        self.engine, self.http, self.permit, self.days, self.out = engine, http, permit, days, out
        self.local_ms, self.monotonic, self.sleep, self.clock_path = local_ms, monotonic, sleep, clock_path
        self.adapter = BinanceSpotAdapter(http, local_ms=local_ms)
        self.history: TrustedNow | None = None
        self.offset: Any = None
        self.next_clock = self.next_check = self.next_ticker = 0.0
        self.series: dict[str, _Series] = {}
        self.conn: Any = None
        self.reconnect_at = 0.0

    def say(self, text: str) -> None:
        print(text, file=self.out, flush=True)

    def tick(self) -> None:
        now = self.monotonic()
        if now >= self.next_check:
            self.lease = renew(self.engine, self.lease)
            self.permit.check()
            self.next_check = now + PERMIT_EVERY_S
        if now >= self.next_ticker:  # the price a pretend buy is checked against; candles alone do not move it
            self.next_ticker = now + TICKER_EVERY_S
            try:
                store_tickers_fenced(self.engine, self.lease, self.adapter.tickers(ALLOWED_SYMBOLS))
            except (ProviderUnavailable, MetadataRefused) as exc:  # a restriction is another error and stops us
                self.say(f"price refresh failed ({type(exc).__name__}); trying again")
        if now >= self.next_clock:
            self.next_clock = now + CLOCK_EVERY_S
            try:
                self.offset = self.adapter.server_time()
            except (ProviderUnavailable, ClockMeasurementRejected) as exc:
                if self.offset is None:
                    raise
                # keep the old measurement: it expires by itself, and reconnecting has its own limit
                self.say(f"clock check failed ({type(exc).__name__}); trying again")
                return
            if self.clock_path is not None:
                clock_file.save(self.offset, self.clock_path)

    def trusted(self) -> TrustedNow | ClockRefusal:
        got = trusted_now(self.local_ms(), self.offset, self.history)
        if not isinstance(got, ClockRefusal):
            self.history = got
        return got

    def connect(self) -> None:
        try:
            self.conn = self.permit.connect("streams=" + "/".join(self.series))
        except InvalidStatus as exc:
            status = exc.response.status_code
            if status in _STATUS:
                self.permit.record(_STATUS[status], status,
                                   classify_retry_after(exc.response.headers.get("Retry-After")))
                raise _Stop(f"Binance refused the stream (HTTP {status})") from None
            self.disconnected(f"HTTP {status}")
        except (OSError, WebSocketException) as exc:  # TimeoutError is an OSError
            self.disconnected(type(exc).__name__)
        else:
            self.say("connected: checking every series for missing candles")
            for one in self.series.values():
                one.feed(Connected(), self.monotonic())
                one.feed(Subscribed(), self.monotonic())

    def disconnected(self, why: str) -> None:
        if self.conn is not None:
            self.conn.close()
            self.conn = None
        delay = 0.0
        for one in self.series.values():
            for action in one.feed(Disconnected(), self.monotonic()):
                if isinstance(action, Wait):
                    delay = max(delay, action.delay_ms / 1000)
            if one.state.phase is Phase.STOPPED:
                raise _Stop(f"gave up reconnecting ({why})")
        self.reconnect_at = self.monotonic() + delay
        self.say(f"disconnected ({why}); trying again in {delay:.0f} s")

    def receive(self) -> None:
        """Take everything that has arrived, waiting up to a second for the first message."""
        timeout = 1.0
        for _ in range(1_000):
            try:
                message = self.conn.recv(timeout=timeout)
            except TimeoutError:
                return
            except (OSError, WebSocketException) as exc:
                self.disconnected(type(exc).__name__)
                return
            timeout = 0.0
            if not self.notice(message):
                self.disconnected("the server announced a shutdown")
                return

    def notice(self, message: str | bytes) -> bool:
        """False when the server says it is shutting down. Anything unreadable is ignored: it is only a doorbell."""
        if len(message) > MAX_MESSAGE_BYTES:
            return True
        try:
            wrapper = json.loads(message)
            name, data = wrapper["stream"], wrapper["data"]
            if name == "!serverShutdown":
                return False
            one = self.series[name]
            parsed = parse_kline_notice(json.dumps(data), exchange=Exchange.BINANCE, symbol=one.config.symbol,
                                        timeframe=one.config.timeframe)
        except (ValueError, KeyError, TypeError, RecursionError, NoticeError):
            return True
        one.feed(Notice(parsed), self.monotonic())
        return True

    def backfill(self) -> None:
        """Run at most one due reconciliation, so messages keep being read between them."""
        now_s = self.monotonic()
        ready = [s for s in self.series.values() if s.pending is not None and s.due <= now_s]
        if not ready:  # everything due is stored: tell whoever waits for prices, once per batch
            if self.new_candles and self.after_candles is not None:
                now = self.trusted()
                if not isinstance(now, ClockRefusal):
                    self.new_candles = False
                    self.after_candles(now.effective_ms)
            return
        one = min(ready, key=lambda s: s.due)
        request, one.pending = one.pending, None
        assert request is not None  # noqa: S101  (filtered above)
        now = self.trusted()
        if isinstance(now, ClockRefusal):
            one.feed(ClockRefused(request.request_id), now_s)
            return
        chosen = now.effective_ms - MAX_ROUND_TRIP_MS
        window = target_range(one.config, chosen)
        if window is None:
            return
        key = (Exchange.BINANCE, one.config.symbol, one.config.timeframe)
        event: Event
        try:
            out = run_backfill_on(self.engine, self.lease, self.http, key, target_start_ms=window[0],
                                  target_end_ms=window[1], local_ms=self.local_ms, previous=self.history,
                                  max_requests=one.config.max_requests)
        except InvalidBackfillInput:
            event = ClockRefused(request.request_id)  # not closed yet for the executor
        else:
            self.history = out.clock_history or self.history
            if out.status is BackfillStatus.PROVIDER_RESTRICTED:
                raise _Stop(f"Binance data access stopped: {out.provider_restriction}")
            if out.status is BackfillStatus.CLOCK_REFUSED:
                event = ClockRefused(request.request_id)
            else:
                event, _ = backfill_result(request.request_id, window, chosen, out, key)
            if out.inserted:
                self.new_candles = True
                self.say(f"{one.config.symbol} {one.config.timeframe.value:>3}: stored={out.inserted}")
        one.feed(event, self.monotonic())

    def run(self, keep_running: Callable[[], bool]) -> None:
        self.tick()
        now = self.trusted()
        if isinstance(now, ClockRefusal):
            raise _Stop("this computer's clock and Binance's clock disagree too much")
        for symbol in ALLOWED_SYMBOLS:
            for timeframe in Timeframe:
                one = _Series(symbol, timeframe, now.effective_ms, self.days)
                one.feed(Start(), self.monotonic())
                self.series[stream_name(symbol, timeframe)] = one
        while keep_running():
            self.tick()
            if self.conn is None:
                if self.monotonic() >= self.reconnect_at:
                    self.connect()
                else:
                    self.sleep(1.0)
                continue
            self.receive()
            if self.conn is not None:
                self.backfill()


def live(engine: Engine, http: JsonGetter, permit: StreamPermit, days: int, out: TextIO, *,
         local_ms: Callable[[], int] = lambda: time.time_ns() // 1_000_000,
         monotonic: Callable[[], float] = time.monotonic, sleep: Callable[[float], None] = time.sleep,
         clock_path: Any = None, keep_running: Callable[[], bool] = lambda: True,
         after_candles: Callable[[int], None] | None = None) -> bool:
    """True when `keep_running` ended it; False when something stopped it."""
    lease = acquire(engine, LEASE_NAME, str(uuid.uuid4()), label="live")
    if isinstance(lease, AcquireRefusal):
        print(f"refused: another market data process is running ({lease.value})", file=out)
        return False
    runtime = _Runtime(engine, http, permit, days, out, local_ms, monotonic, sleep, clock_path, lease, after_candles)
    try:
        runtime.run(keep_running)
        return True
    except (_Stop, ProviderError, ClockMeasurementRejected, LeaseLost, CommitOutcomeUnknown) as exc:
        print(f"stopped: {type(exc).__name__}: {exc}", file=out)
        return False
    finally:
        if runtime.conn is not None:
            runtime.conn.close()
        permit.finish(GateOutcome.SUCCESS)  # releases only a marker that is still ours
        release(engine, runtime.lease)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m tradeplat.market_data.live",
                                     description="Keep BTC and ETH candles up to date from Binance public data.")
    parser.add_argument("--days", type=int, default=1, choices=range(1, MAX_DAYS + 1), metavar=f"1..{MAX_DAYS}",
                        help="how far back missing candles are repaired (default 1)")
    args = parser.parse_args(argv)
    settings = Settings()
    sessions = make_sessionmaker(settings.database_url)
    engine = sessions.kw["bind"]
    identity = read_identity()
    if identity is None:
        print("refused: access has never been allowed here (see network_cli allow --stream)", file=sys.stderr)
        return 2
    try:
        with open_binance_session(engine, identity) as http:
            permit = open_binance_stream_permit(engine, identity)
            cfg, paper = load_risk_config(settings.risk_config_path), load_paper_config(settings.paper_config_path)

            def fill_orders(now_ms: int) -> None:  # pretend orders, stops and targets; no request to Binance
                auto_update(sessions, cfg, paper, datetime.fromtimestamp(now_ms / 1000, UTC),
                            lambda line: print(line, flush=True))

            return 0 if live(engine, http, permit, args.days, sys.stdout, clock_path=clock_file.PATH,
                             after_candles=fill_orders) else 1
    except KeyboardInterrupt:
        print("stopped by you")
        return 0
    except ProviderError as exc:
        print(f"refused: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
