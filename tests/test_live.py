"""The live stream (D-040), offline: a fake Binance REST behind a MockTransport and a scripted connection."""
import io
import json
import threading
import warnings

import httpx
import pytest
from sqlalchemy import text
from websockets.exceptions import ConnectionClosedError
from websockets.sync.server import serve

from tests.test_download import NOW, fake
from tradeplat.core.timeframes import Timeframe
from tradeplat.db import make_sessionmaker
from tradeplat.market_data import live as live_module
from tradeplat.market_data.lease import LeaseLost
from tradeplat.market_data.live import live, stream_name
from tradeplat.market_data.network_binance import (
    WS_HOST,
    WS_POLICY,
    _dial,
    _NoRedirect,
    open_binance_stream_permit,
)
from tradeplat.market_data.network_capabilities import activation_readiness, validate_policy
from tradeplat.market_data.network_cli import main as cli
from tradeplat.market_data.network_cli import read_identity
from tradeplat.market_data.providers.base import GateOutcome, ProviderError, ProviderGateUnavailable
from tradeplat.market_data.providers.binance.adapter import make_transport


class Time:
    def __init__(self):
        self.s = 0.0

    def __call__(self):
        return self.s

    def ms(self):
        return NOW + int(self.s * 1000)

    def sleep(self, seconds):
        self.s += seconds


class Conn:
    """Delivers the scripted messages, then behaves as told. Waiting moves the fake clock."""

    def __init__(self, clock, messages=(), then=TimeoutError):
        self.clock, self.messages, self.then, self.closed = clock, list(messages), then, False

    def recv(self, timeout):
        if self.messages:
            return self.messages.pop(0)
        self.clock.sleep(timeout)
        raise self.then

    def close(self):
        self.closed = True


class Permit:
    def __init__(self, conns):
        self.conns, self.queries, self.finished, self.revoked = list(conns), [], None, False

    def check(self):
        if self.revoked:
            raise ProviderGateUnavailable("revoked", request_sent=False)

    def connect(self, query):
        self.check()
        self.queries.append(query)
        return self.conns.pop(0)

    def finish(self, outcome):
        self.finished = outcome


def message(symbol, timeframe, opened, closed=True):
    kline = {"t": opened, "T": opened + timeframe.duration_ms - 1, "s": symbol, "i": timeframe.value, "o": "1",
             "x": closed}
    return json.dumps({"stream": stream_name(symbol, timeframe),
                       "data": {"e": "kline", "E": opened + timeframe.duration_ms, "s": symbol, "k": kline}})


def run(postgres_db, permit, clock, seconds, handler=fake, down=lambda: False, after=None):
    engine = make_sessionmaker(postgres_db).kw["bind"]
    out = io.StringIO()

    def rest(request):
        if down():
            raise httpx.ConnectError("no network", request=request)
        if request.url.path.endswith("/time"):
            return httpx.Response(200, json={"serverTime": clock.ms()})
        return handler(request)

    with make_transport(http_transport=httpx.MockTransport(rest), clock=clock, sleep=clock.sleep) as http:
        ended = live(engine, http, permit, 1, out, local_ms=clock.ms, monotonic=clock, sleep=clock.sleep,
                     keep_running=lambda: clock.s < seconds, after_candles=after)
    engine.dispose()
    return ended, out.getvalue()


def test_it_fills_on_connect_then_fetches_the_candle_a_message_announces(postgres_db):
    clock = Time()
    minute = Timeframe.M1
    next_open = minute.floor(NOW)  # still forming at the start; closed once a minute has passed
    junk = ["not json", "[]", json.dumps({"stream": "other", "data": {}}), "x" * 10_000]
    conn = Conn(clock, junk)
    original = conn.recv

    def recv(timeout):
        if clock.s > 70 and not getattr(conn, "sent", False):
            conn.sent = True
            return message("BTCUSDT", minute, next_open)
        return original(timeout)

    conn.recv = recv
    permit = Permit([conn])
    ended, out = run(postgres_db, permit, clock, 120)
    assert ended, out
    assert permit.queries[0].startswith("streams=btcusdt@kline_1m/") and permit.queries[0].count("@kline_") == 16
    assert out.count("BTCUSDT  1m: stored=") == 2, out  # the first fill, then the announced candle
    assert conn.closed and permit.finished is GateOutcome.SUCCESS


def test_a_dropped_connection_is_reconnected_and_reconciled_again(postgres_db):
    clock = Time()
    first, second = Conn(clock, then=OSError), Conn(clock)
    permit = Permit([first, second])
    ended, out = run(postgres_db, permit, clock, 100)
    assert ended, out
    assert len(permit.queries) == 2 and first.closed and "disconnected (OSError)" in out
    assert out.count("connected: checking") == 2


class Outage(Permit):
    """Connections are refused until `until` on the fake clock."""

    def __init__(self, conns, clock, until):
        super().__init__(conns)
        self.clock, self.until = clock, until

    def connect(self, query):
        if self.queries and self.clock.s < self.until:
            self.check()
            raise OSError("no network")
        return super().connect(query)


def cut_at(clock, seconds):
    """A connection Binance (or the network) closes once the fake clock passes `seconds`."""
    conn = Conn(clock)
    original = conn.recv

    def recv(timeout):
        if clock.s >= seconds:
            raise ConnectionClosedError(None, None)
        return original(timeout)

    conn.recv = recv
    return conn


def test_a_network_outage_over_several_candles_leaves_no_gap(postgres_db):
    clock = Time()
    permit = Outage([cut_at(clock, 10), Conn(clock)], clock, until=300)
    ended, out = run(postgres_db, permit, clock, 450, down=lambda: 10 <= clock.s < 300)
    assert ended, out
    assert "clock check failed" in out and out.count("connected: checking") == 2
    engine = make_sessionmaker(postgres_db).kw["bind"]
    with engine.connect() as c:
        low, high, count = c.execute(text(
            "select min(open_time_ms), max(open_time_ms), count(*) from candles "
            "where symbol = 'BTCUSDT' and timeframe = '1m'")).one()
    engine.dispose()
    assert high >= NOW + 240_000 and (high - low) // 60_000 + 1 == count


def test_an_outage_that_does_not_end_gives_up(postgres_db):
    clock = Time()
    permit = Outage([cut_at(clock, 10)], clock, until=1e9)
    ended, out = run(postgres_db, permit, clock, 5_000, down=lambda: clock.s >= 10)
    assert not ended and "gave up reconnecting" in out and clock.s < 900, out


def test_a_lost_lease_stops_the_stream(postgres_db, monkeypatch):
    clock = Time()
    conn = Conn(clock)

    def lost(engine, lease):
        if clock.s > 5:
            raise LeaseLost("taken over")
        return lease

    monkeypatch.setattr(live_module, "renew", lost)
    ended, out = run(postgres_db, Permit([conn]), clock, 1_000)
    assert not ended and "LeaseLost" in out and conn.closed, out


def test_a_server_shutdown_notice_reconnects(postgres_db):
    clock = Time()
    notice = json.dumps({"stream": "!serverShutdown", "data": {}})
    permit = Permit([Conn(clock, [notice]), Conn(clock)])
    ended, out = run(postgres_db, permit, clock, 30)
    assert ended and len(permit.queries) == 2, out


def test_losing_permission_disconnects_and_stops(postgres_db):
    clock = Time()
    conn = Conn(clock)
    permit = Permit([conn])
    original = conn.recv

    def recv(timeout):
        permit.revoked = clock.s > 5
        return original(timeout)

    conn.recv = recv
    ended, out = run(postgres_db, permit, clock, 1_000)
    assert not ended and "revoked" in out and conn.closed and clock.s < 30


def test_a_rest_restriction_stops_the_runtime(postgres_db):
    clock = Time()
    ended, out = run(postgres_db, Permit([Conn(clock)]), clock, 100,
                     handler=lambda r: httpx.Response(429, headers={"Retry-After": "30"}))
    assert not ended and "stopped:" in out, out


# --- the real permit, without any connection ---

def test_the_stream_policy_is_complete_and_market_data_only():
    assert validate_policy(WS_POLICY) is WS_POLICY and not activation_readiness(WS_POLICY)
    assert WS_POLICY.hosts == (WS_HOST,) and WS_POLICY.endpoints == ("/stream",)


def test_a_redirect_is_never_followed():
    error = ValueError("redirect")
    assert _NoRedirect("wss://data-stream.binance.vision/stream").process_redirect(error) is error


def test_the_real_dialler_reads_from_a_local_server_without_warnings():
    with serve(lambda ws: ws.send("hello"), "127.0.0.1", 0) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        with warnings.catch_warnings():
            warnings.simplefilter("error")
            conn = _dial(f"ws://127.0.0.1:{server.socket.getsockname()[1]}/stream")
            assert conn.recv(timeout=5) == "hello"
            conn.close()
        server.shutdown()


def test_the_stream_needs_its_own_permission_and_revoke_ends_it(postgres_db, tmp_path):
    ids = tmp_path / "id"

    def command(*argv):
        out = io.StringIO()
        assert cli(list(argv), database_url=postgres_db, id_path=ids, out=out, err=out) == 0, out.getvalue()
        return out.getvalue()

    dialled = []
    engine = make_sessionmaker(postgres_db).kw["bind"]

    def permit():
        made = open_binance_stream_permit(engine, read_identity(ids))
        made._dial = dialled.append
        return made

    command("allow", "--reason", "t", "--confirm", "ALLOW")  # REST only
    with pytest.raises(ProviderError):
        permit().connect("streams=a")
    assert dialled == []  # refused before anything is dialled
    command("allow", "--reason", "t", "--confirm", "ALLOW", "--stream")
    held = permit()
    held.connect("streams=a")
    assert dialled == ["wss://data-stream.binance.vision/stream?streams=a"]
    assert command("status").count(": ON") == 2
    command("revoke", "--reason", "t", "--confirm", "REVOKE")
    with pytest.raises(ProviderError):
        held.check()
    assert command("status").count(": OFF") == 2
    engine.dispose()


@pytest.mark.parametrize("first_fails", [False, True])
def test_the_buy_price_is_kept_fresh(postgres_db, first_fails):
    clock, failed = Time(), []

    def moving(request):
        if not request.url.path.endswith("/ticker/24hr"):
            return fake(request)
        if first_fails and clock.s < 8:  # outlasts the HTTP retries (about 4 s)
            failed.append(1)
            raise httpx.ConnectError("no network", request=request)
        body = json.loads(fake(request).content)
        return httpx.Response(200, json=[row | {"closeTime": clock.ms()} for row in body])

    ended, out = run(postgres_db, Permit([Conn(clock)]), clock, 35, handler=moving)
    assert ended, out
    assert ("price refresh failed" in out) is first_fails is bool(failed), out
    engine = make_sessionmaker(postgres_db).kw["bind"]
    with engine.connect() as c:
        stored = c.execute(text("select exchange_time_ms from tickers where symbol = 'BTCUSDT'")).scalar_one()
    engine.dispose()
    assert stored >= NOW + 20_000


def test_new_candles_are_reported_once_per_batch(postgres_db):
    clock, told = Time(), []
    ended, out = run(postgres_db, Permit([Conn(clock)]), clock, 35, after=told.append)
    assert ended, out
    assert len(told) == 1 and told[0] >= NOW - 1_000, (told, out)  # the first fill of all 16 series, then nothing new
