"""The download runner, offline: a fake Binance behind a MockTransport."""
import io
import json

import httpx
import pytest

from tradeplat.core.timeframes import Timeframe
from tradeplat.db import make_sessionmaker
from tradeplat.market_data.clock_file import ClockFileTime
from tradeplat.market_data.download import MIN_CANDLES, download, main, target
from tradeplat.market_data.providers.binance.adapter import make_transport

NOW = 1_797_000_000_000


def rules(name):
    return {"symbol": name, "status": "TRADING", "isSpotTradingAllowed": True, "baseAsset": name[:3],
            "quoteAsset": "USDT", "filters": [
                {"filterType": "PRICE_FILTER", "tickSize": "0.01"},
                {"filterType": "LOT_SIZE", "stepSize": "0.001", "minQty": "0.001", "maxQty": "100"},
                {"filterType": "NOTIONAL", "minNotional": "5"}]}


def fake(request):
    if request.url.path.endswith("/time"):
        return httpx.Response(200, json={"serverTime": NOW})
    q = request.url.params
    if request.url.path.endswith("/exchangeInfo"):
        return httpx.Response(200, json={"symbols": [rules(n) for n in json.loads(q["symbols"])]})
    if request.url.path.endswith("/ticker/24hr"):
        numbers = ("lastPrice", "bidPrice", "askPrice", "volume", "quoteVolume", "priceChangePercent")
        return httpx.Response(200, json=[{"symbol": n, "closeTime": NOW, **dict.fromkeys(numbers, "1")}
                                         for n in json.loads(q["symbols"])])
    step = Timeframe(q["interval"]).duration_ms
    start, end, limit = int(q["startTime"]), int(q["endTime"]), int(q["limit"])
    rows = [[t, "10", "12", "9", "11", "5", t + step - 1, "55", 3, "2", "22", "0"]
            for t in range(start, end + 1, step)][:limit]
    return httpx.Response(200, json=rows)


def test_every_series_is_filled_and_a_second_run_fetches_nothing(postgres_db, tmp_path):  # the lease needs PostgreSQL
    engine = make_sessionmaker(postgres_db).kw["bind"]
    asked = []

    def counting(request):
        asked.append(request.url.path)
        return fake(request)

    with make_transport(http_transport=httpx.MockTransport(counting)) as http:
        out = io.StringIO()
        assert download(engine, http, 1, out, local_ms=lambda: NOW, clock_path=tmp_path / "c"), out.getvalue()
        mono = json.loads((tmp_path / "c").read_text())["mono_ms"]
        assert ClockFileTime(tmp_path / "c", local_ms=lambda: NOW, mono_ms=lambda: mono)() == NOW
        assert out.getvalue().count("COMPLETE") == 16
        assert "rules: MetadataResult(inserted=2" in out.getvalue()
        assert "tickers: MetadataResult(inserted=2" in out.getvalue()
        first = sum(p.endswith("/klines") for p in asked)
        asked.clear()
        assert download(engine, http, 1, io.StringIO(), local_ms=lambda: NOW)
        assert first > 0 and not [p for p in asked if p.endswith("/klines")]
    engine.dispose()


@pytest.mark.parametrize(("broken", "status"), [("/klines", 451), ("/ticker/24hr", 500)])
def test_a_failed_reply_is_never_reported_as_complete(postgres_db, broken, status):
    engine = make_sessionmaker(postgres_db).kw["bind"]
    asked = []

    def handler(request):
        asked.append(request.url.path)
        return httpx.Response(status) if request.url.path.endswith(broken) else fake(request)

    with make_transport(http_transport=httpx.MockTransport(handler), sleep=lambda _: None) as http:
        out = io.StringIO()
        assert not download(engine, http, 1, out, local_ms=lambda: NOW), out.getvalue()
    if broken == "/klines":  # a restriction stops the run before any market detail is asked for
        assert not [p for p in asked if p.endswith(("/exchangeInfo", "/ticker/24hr"))]
    engine.dispose()


def test_the_target_is_aligned_closed_and_never_tiny():
    for tf in Timeframe:
        start, end = target(tf, NOW, 1)
        assert tf.is_aligned(start) and tf.is_aligned(end) and end + tf.duration_ms <= NOW
        assert (end - start) // tf.duration_ms + 1 >= MIN_CANDLES


@pytest.mark.parametrize("argv", [["--days", "12"], ["--timeframe", "1h", "--days", "367"],
                                  ["--timeframe", "1m", "--days", "12"]])
def test_too_long_a_download_is_refused_before_anything_is_contacted(argv, capsys):
    with pytest.raises(SystemExit) as stop:
        main(argv)
    assert stop.value.code == 2 and "days" in capsys.readouterr().err
