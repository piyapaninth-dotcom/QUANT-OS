import ast
import json
from datetime import UTC, datetime
from decimal import Decimal as D
from pathlib import Path

import pytest

from tradeplat.market_data import order_book as ob
from tradeplat.market_data.order_book import OrderBookError, parse_order_book

OK = {"lastUpdateId": 42, "bids": [["99.50", "1.5"], ["99.40", "2"]], "asks": [["100.50", "0.5"], ["100.60", "3"]]}


def parse(payload=OK, **kw):
    return parse_order_book(payload, exchange="binance", symbol="BTCUSDT", **kw)


def bad(payload=OK, **kw):
    with pytest.raises(OrderBookError):
        parse(payload, **kw)


def with_(**over):
    return {**OK, **over}


def test_valid_snapshot_is_exact_ordered_and_labelled_snapshot_only():
    s = parse(observed_at=datetime(2026, 12, 1, tzinfo=UTC))
    assert (s.exchange.value, s.symbol, s.last_update_id, s.status) == ("binance", "BTCUSDT", 42, "REST_SNAPSHOT_ONLY")
    assert [x.price for x in s.bids] == [D("99.50"), D("99.40")] and s.asks[0].quantity == D("0.5")
    assert s.observed_at == datetime(2026, 12, 1, tzinfo=UTC)
    assert parse().observed_at is None  # never inferred from lastUpdateId


def test_decimal_precision_is_exact_and_json_has_no_floats():
    tiny, huge = "0." + "0" * 17 + "1", "9" * 20 + "." + "9" * 18
    s = parse(with_(bids=[[huge[:-1] + "8", tiny]], asks=[[huge, tiny]]))
    assert s.bids[0].quantity == D(tiny)
    j = s.model_dump_json()
    assert f'"{tiny}"' in j and f'"{huge}"' in j and "e-" not in j.lower()
    assert not [v for v in _walk(json.loads(j)) if isinstance(v, float)]


def _walk(x):
    if isinstance(x, dict):
        for v in x.values():
            yield from _walk(v)
    elif isinstance(x, list):
        for v in x:
            yield from _walk(v)
    else:
        yield x


def test_one_level_book_and_depth_limits():
    assert len(parse(with_(bids=[["1", "1"]], asks=[["2", "1"]])).bids) == 1
    levels = lambda n, start, step: [[str(start + i * step), "1"] for i in range(n)]  # noqa: E731
    big = with_(bids=levels(100, 1000, -1), asks=levels(100, 2000, 1))
    assert len(parse(big).asks) == 100
    bad(with_(bids=levels(101, 1000, -1), asks=levels(100, 2000, 1)))  # 101 > default cap, never truncated
    assert len(parse(big, max_depth=100).bids) == 100
    bad(big, max_depth=99)


@pytest.mark.parametrize("depth", [0, -1, True, 1.5, "5", None])
def test_invalid_max_depth(depth):
    bad(max_depth=depth)


@pytest.mark.parametrize("payload", [
    None, [], "x", {}, {"lastUpdateId": 1, "bids": [["1", "1"]]}, {**OK, "extra": 1}, {**OK, "E": 1},
    with_(lastUpdateId=0), with_(lastUpdateId=-5), with_(lastUpdateId=True), with_(lastUpdateId="42"),
    with_(lastUpdateId=4.0), with_(lastUpdateId=None),
])
def test_payload_shape_and_update_id(payload):
    bad(payload)


@pytest.mark.parametrize("level", [
    ["1"], ["1", "1", "1"], "1 1", [1, 1], ["1", 1], [1.5, "1"], None, {"price": "1"}, ("1", "1"),
])
def test_malformed_level(level):
    bad(with_(bids=[level]))
    bad(with_(asks=[level]))


@pytest.mark.parametrize("value", ["0", "0.0", "-1", "-0.1", "NaN", "Infinity", "-Infinity", "1e5", "1E-8", "+1", " 1",
                                   "1 ", "1_0", "", ".5", "5.", "0x10", "١٢"])
def test_price_and_quantity_must_be_plain_positive_decimals(value):
    bad(with_(bids=[[value, "1"]]))
    bad(with_(asks=[[value, "1"]]))
    bad(with_(bids=[["1", value]]))
    bad(with_(asks=[["200", value]]))


def test_duplicate_unsorted_crossed_locked_and_missing_sides():
    bad(with_(bids=[["99", "1"], ["99", "2"]]))
    bad(with_(asks=[["101", "1"], ["101", "2"]]))
    bad(with_(bids=[["99", "1"], ["99.5", "1"]]))  # ascending bids
    bad(with_(asks=[["101", "1"], ["100.7", "1"]]))  # descending asks
    bad(with_(bids=[["101", "1"]], asks=[["100", "1"]]))  # crossed
    bad(with_(bids=[["100", "1"]], asks=[["100", "1"]]))  # locked
    bad(with_(bids=[]))
    bad(with_(asks=[]))
    bad({"lastUpdateId": 1, "bids": [], "asks": []})
    bad(with_(bids="x"))


def test_invalid_symbol_exchange_and_observation_time():
    for sym in ("btcusdt", "BTC-USDT", "", "B", None, "BTC USDT", "A" * 21):
        with pytest.raises(OrderBookError):
            parse_order_book(OK, exchange="binance", symbol=sym)
    for ex in ("kraken", "", None, "BINANCE", 3):
        with pytest.raises(OrderBookError):
            parse_order_book(OK, exchange=ex, symbol="BTCUSDT")
    bad(observed_at=datetime(2026, 12, 1))  # naive
    bad(observed_at="2026-12-01")


def test_errors_never_echo_payload_content():
    secret = "SECRET-VALUE-123"
    with pytest.raises(OrderBookError) as e:
        parse(with_(bids=[[secret, "1"]]))
    assert secret not in str(e.value)


def test_nothing_is_repaired_input_is_not_mutated_and_output_is_deterministic():
    payload = json.loads(json.dumps(OK))
    before = json.dumps(payload)
    assert parse(payload) == parse(payload)
    assert json.dumps(payload) == before


def test_immutability():
    s = parse()
    with pytest.raises(Exception, match="frozen"):
        s.symbol = "ETHUSDT"
    with pytest.raises(Exception, match="frozen"):
        s.bids[0].price = D("1")
    assert isinstance(s.bids, tuple)


def test_module_is_pure_no_network_database_clock_or_trading_imports():
    tree = ast.parse(Path(ob.__file__).read_text(encoding="utf-8"))
    mods = {n.module or "" for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)} | {
        a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    banned = ("sqlalchemy", "httpx", "socket", "requests", "time", "os", "subprocess", "tradeplat.db",
              "tradeplat.trading", "tradeplat.execution", "tradeplat.market_data.providers",
              "tradeplat.market_data.lease")
    assert not [m for m in mods if m in banned or m.startswith(tuple(b + "." for b in banned))]
    assert "datetime.now" not in ast.unparse(tree) and "utcnow" not in ast.unparse(tree)


def test_the_depth_path_is_still_not_on_the_transport_allowlist():
    from tradeplat.market_data.providers.binance import endpoints
    assert not [n for n in dir(endpoints) if "DEPTH" in n.upper() or "BOOK" in n.upper()]
    assert "depth" not in Path(endpoints.__file__).read_text(encoding="utf-8").lower().replace("defence in depth", "")
