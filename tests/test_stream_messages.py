"""M2-C7: the strict stream notice parser. All messages are SYNTHETIC and their field names are provisional."""
import dataclasses
import json

import pytest

from tradeplat.core.timeframes import Timeframe
from tradeplat.market_data.models import Exchange
from tradeplat.market_data.stream_messages import MAX_MESSAGE_BYTES, NoticeError, parse_kline_notice

DAY = 86_400_000
MONDAY = 4 * DAY + 2900 * 7 * DAY  # a Monday 00:00 UTC, on every timeframe's grid


def message(tf=Timeframe.M1, symbol="BTCUSDT", opened=MONDAY, closed=True, top=None, kline=None):
    k = {"t": opened, "T": opened + tf.duration_ms - 1, "s": symbol, "i": tf.value, "x": closed, "o": "1.5",
         **(kline or {})}
    return json.dumps({"e": "kline", "E": opened + tf.duration_ms, "s": symbol, "k": k, **(top or {})})


def parse(payload, symbol="BTCUSDT", tf=Timeframe.M1, exchange=Exchange.BINANCE):
    return parse_kline_notice(payload, exchange=exchange, symbol=symbol, timeframe=tf)


@pytest.mark.parametrize("symbol", ["BTCUSDT", "ETHUSDT"])
@pytest.mark.parametrize("tf", list(Timeframe), ids=str)
@pytest.mark.parametrize("closed", [False, True])
def test_every_timeframe_and_symbol(symbol, tf, closed):
    notice = parse(message(tf, symbol, closed=closed).encode(), symbol, tf)
    assert (notice.symbol, notice.timeframe, notice.open_time_ms, notice.closed) == (symbol, tf, MONDAY, closed)
    assert notice.close_time_ms == MONDAY + tf.duration_ms - 1


def test_a_notice_carries_no_prices_is_immutable_and_has_a_deterministic_identity():
    notice = parse(message())
    assert {f.name for f in dataclasses.fields(notice)} == {
        "exchange", "symbol", "timeframe", "open_time_ms", "close_time_ms", "event_time_ms", "closed"}
    assert notice.identity == parse(message()).identity != parse(message(closed=False)).identity
    with pytest.raises(dataclasses.FrozenInstanceError):
        notice.closed = False


@pytest.mark.parametrize("tf", [Timeframe.D1, Timeframe.W1], ids=str)
def test_days_start_at_midnight_and_weeks_on_monday(tf):
    with pytest.raises(NoticeError, match="grid"):
        parse(message(tf, opened=MONDAY + 3_600_000), tf=tf)
    if tf is Timeframe.W1:
        with pytest.raises(NoticeError, match="grid"):
            parse(message(tf, opened=MONDAY + DAY), tf=tf)


@pytest.mark.parametrize("bad", [
    message(top={"e": "trade"}), message(top={"s": "ETHUSDT"}), message(kline={"s": "ETHUSDT"}),
    message(kline={"i": "5m"}), message(symbol="btcusdt"), message(symbol="BTCUSDТ"),
    message(kline={"x": "true"}), message(kline={"x": 1}), message(kline={"t": str(MONDAY)}),
    message(kline={"t": True}), message(kline={"t": -60_000, "T": -1}), message(kline={"T": MONDAY + 60_000}),
    message(top={"E": -1}), message(top={"E": 10**20}), message(top={"E": "１"}), message(top={"E": None}),
    message(kline={"o": [1]}), message(top={"extra": {"a": 1}}), message(top={"k": []}), "[]", "null", "{",
    "", message()[:-1] + ',"e":"kline"}', message().replace('"o": "1.5"', '"o": 1.5'),
    message().replace('"o": "1.5"', '"o": 1e3'), message().replace('"o": "1.5"', '"o": NaN'),
    message().replace('"o": "1.5"', '"o": Infinity'), message().replace('"x": true', '"x": true, "x": false'),
    b"\xff", "[" * 4000, message(top={"pad": "x" * MAX_MESSAGE_BYTES}), "9" * 4000, None, 5,
], ids=lambda v: ascii(v)[-40:])
def test_everything_else_is_refused(bad):
    with pytest.raises(NoticeError):
        parse(bad)


@pytest.mark.parametrize("missing", ["e", "E", "s", "k", "k.t", "k.T", "k.s", "k.i", "k.x"])
def test_every_consumed_field_is_required(missing):
    data = json.loads(message())
    target = data["k"] if missing.startswith("k.") else data
    del target[missing.removeprefix("k.")]
    with pytest.raises(NoticeError):
        parse(json.dumps(data))


@pytest.mark.parametrize("kw", [{"exchange": Exchange.BYBIT}, {"symbol": "ETHUSDT"}, {"tf": Timeframe.H1}])
def test_the_expected_series_is_enforced(kw):
    with pytest.raises(NoticeError):
        parse(message(), **kw)
