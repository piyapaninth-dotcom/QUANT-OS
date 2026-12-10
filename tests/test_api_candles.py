"""GET /api/v1/candles (M2-C4b): HTTP behaviour only. Query rules and SQL are tested in test_candle_api.py."""
import json
import socket
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, create_engine, event, func, select, text
from sqlalchemy.orm import Session

from tests.conftest import migrate
from tests.test_candle_api import BTC, DUR, MON, H, add
from tradeplat.api import main as api_main
from tradeplat.api.main import create_app
from tradeplat.core.config import Settings
from tradeplat.core.timeframes import Timeframe
from tradeplat.db import CandleRow
from tradeplat.market_data.candle_api import CandleApiCode, CandleApiError

URL = "/api/v1/candles"


class Env:
    def __init__(self, tmp_path):
        self.url = migrate(f"sqlite:///{tmp_path / 'c.db'}")
        self.engine = create_engine(self.url)
        self.settings = Settings(_env_file=None, app_env="test", database_url=self.url, operator_token="op-secret")

    def get(self, **params):
        base = {"exchange": "binance", "symbol": BTC, "timeframe": "1h", "start_ms": str(MON)}
        with TestClient(create_app(self.settings)) as c:
            return c.get(URL, params={k: v for k, v in (base | params).items() if v is not None})


@pytest.fixture
def env(tmp_path):
    return Env(tmp_path)


def parse(r):
    return json.loads(r.text, parse_float=lambda s: pytest.fail(f"float in JSON: {s}"))


def test_a_valid_request_returns_the_documented_shape(env):
    add(env.engine, range(3))
    r = env.get()
    body = parse(r)
    assert r.status_code == 200 and r.headers["content-type"].startswith("application/json")
    assert {"exchange", "symbol", "timeframe", "start_ms", "end_ms", "candles", "count", "has_more",
            "next_after_open_time_ms", "gaps_within_page", "completeness", "freshness"} <= set(body)
    assert (body["exchange"], body["symbol"], body["timeframe"], body["start_ms"], body["end_ms"]) == (
        "binance", BTC, "1h", MON, None)
    assert (body["count"], body["has_more"], body["next_after_open_time_ms"]) == (3, False, None)
    assert body["completeness"]["checked"] is False and body["freshness"] == {"evaluated": False}
    assert set(body["candles"][0]) == {"open_time_ms", "open", "high", "low", "close", "volume", "quote_volume",
                                       "trade_count", "provider_close_time_ms", "source", "fetched_at", "revision",
                                       "corrected"}


def test_default_limit_is_500_and_limit_1000_is_accepted(env):
    add(env.engine, range(1001))
    assert parse(env.get())["count"] == 500 and parse(env.get())["has_more"] is True
    big = parse(env.get(limit="1000"))
    assert big["count"] == 1000 and big["has_more"] is True and big["next_after_open_time_ms"] == MON + 999 * H


@pytest.mark.parametrize("tf", list(Timeframe), ids=lambda t: t.value)
def test_every_timeframe_is_served(env, tf):
    add(env.engine, [0, 1], tf=tf)
    body = parse(env.get(timeframe=tf.value))
    assert [c["open_time_ms"] for c in body["candles"]] == [MON, MON + DUR[tf]] and body["timeframe"] == tf.value


def test_weekly_requests_must_start_on_a_monday(env):
    add(env.engine, [0], tf=Timeframe.W1)
    assert env.get(timeframe="1w").status_code == 200
    r = env.get(timeframe="1w", start_ms=str(MON + 3 * DUR[Timeframe.D1]))  # a Thursday
    assert r.status_code == 400 and parse(r)["error"] == "UNALIGNED_TIME"


@pytest.mark.parametrize("params, error", [
    ({"exchange": "kraken"}, "INVALID_EXCHANGE"), ({"exchange": None}, "INVALID_EXCHANGE"),
    ({"symbol": "btcusdt"}, "INVALID_SYMBOL"), ({"symbol": None}, "INVALID_SYMBOL"),
    ({"timeframe": "2h"}, "INVALID_TIMEFRAME"), ({"timeframe": None}, "INVALID_TIMEFRAME"),
    ({"start_ms": None}, "MISSING_START"),
    ({"start_ms": str(MON + 1)}, "UNALIGNED_TIME"), ({"end_ms": str(MON + 7)}, "UNALIGNED_TIME"),
    ({"start_ms": "abc"}, "UNALIGNED_TIME"), ({"start_ms": "1.5"}, "UNALIGNED_TIME"),
    ({"start_ms": "-3600000"}, "UNALIGNED_TIME"), ({"start_ms": "true"}, "UNALIGNED_TIME"),
    ({"start_ms": "9" * 400}, "UNALIGNED_TIME"),
    ({"end_ms": str(MON - H)}, "RANGE_INVERTED"),
    ({"limit": "0"}, "LIMIT_OUT_OF_RANGE"), ({"limit": "1001"}, "LIMIT_OUT_OF_RANGE"),
    ({"limit": "abc"}, "LIMIT_OUT_OF_RANGE"), ({"limit": "true"}, "LIMIT_OUT_OF_RANGE"),
    ({"limit": "-1"}, "LIMIT_OUT_OF_RANGE"), ({"limit": ""}, "LIMIT_OUT_OF_RANGE"),
    ({"after": str(MON + 1)}, "INVALID_CURSOR"), ({"after": "x"}, "INVALID_CURSOR"),
    ({"after": str(MON - H)}, "INVALID_CURSOR"),
])
def test_bad_input_is_a_400_with_a_stable_body_never_a_422(env, params, error):
    r = env.get(**params)
    assert r.status_code == 400 and parse(r) == {"error": error, "detail": parse(r)["detail"]}
    assert set(parse(r)) == {"error", "detail"} and isinstance(parse(r)["detail"], str)


def test_errors_do_not_echo_the_query_or_leak_internals(env):
    r = env.get(symbol="X'; DROP TABLE candles;--")
    assert r.status_code == 400
    for leak in ("DROP", "sqlite", "c.db", "op-secret", "Traceback", "SELECT"):
        assert leak not in r.text


def test_an_empty_database_and_an_empty_range_are_200_with_no_candles(env):
    body = parse(env.get())
    assert (body["count"], body["candles"], body["has_more"]) == (0, [], False)
    add(env.engine, [10])
    assert parse(env.get(start_ms=str(MON), end_ms=str(MON + 2 * H)))["candles"] == []


def test_decimals_optional_nulls_and_revision_over_http(env):
    add(env.engine, [0], open=Decimal("0.00000001"), high=Decimal("99999999999999999999.999999999999999999"),
        close=Decimal("1E+3"), quote_volume=None, trade_count=None, provider_close_time_ms=None)
    add(env.engine, [1], revision=2, close=Decimal("7.5"))
    r = env.get()
    assert "E-" not in r.text and "e-" not in r.text
    first, second = parse(r)["candles"]
    assert (first["open"], first["high"], first["close"]) == (
        "0.00000001", "99999999999999999999.999999999999999999", "1000")
    assert (first["quote_volume"], first["trade_count"], first["provider_close_time_ms"]) == (None, None, None)
    assert (first["revision"], first["corrected"], second["revision"], second["corrected"]) == (1, False, 2, True)


def test_the_2501_candle_walk_over_http_has_no_duplicate_and_no_skip(env):
    add(env.engine, range(2501))
    seen, after, pages = [], None, 0
    with TestClient(create_app(env.settings)) as c:
        while True:
            params = {"exchange": "binance", "symbol": BTC, "timeframe": "1h", "start_ms": MON, "limit": 1000}
            if after is not None:
                params["after"] = after
            body = parse(c.get(URL, params=params))
            pages += 1
            seen += [x["open_time_ms"] for x in body["candles"]]
            if not body["has_more"]:
                break
            after = body["next_after_open_time_ms"]
    assert pages == 3 and seen == [MON + n * H for n in range(2501)]


def test_gap_metadata_and_its_scope_are_in_the_response(env):
    add(env.engine, [0, 1, 4])
    g = parse(env.get())["gaps_within_page"]
    assert g["missing_slots"] == 2 and g["gaps"] == [
        {"first_open_ms": MON + 2 * H, "last_open_ms": MON + 3 * H, "count": 2}] and g["truncated"] is False
    assert "this page only" in g["scope"]


def test_an_unreadable_database_is_a_503_without_sql_or_paths(env):
    with env.engine.begin() as conn:
        conn.execute(text("DROP TABLE candles"))
    r = env.get()
    assert r.status_code == 503 and parse(r)["error"] == "DATABASE_UNAVAILABLE"
    for leak in ("candles", "sqlite", "c.db", "OperationalError", "SELECT"):
        assert leak not in r.text


def test_the_route_maps_a_database_error_from_the_reader_to_503(env, monkeypatch):
    def dead(*a, **k):
        raise CandleApiError(CandleApiCode.DATABASE_UNAVAILABLE, "the database could not be read")

    monkeypatch.setattr(api_main, "read_candle_page", dead)
    assert env.get().status_code == 503


def test_the_route_reads_only_stores_nothing_and_opens_no_socket(env, monkeypatch):
    add(env.engine, range(3))
    statements = []
    listener = lambda c, cur, stmt, p, ctx, many: statements.append(stmt)  # noqa: E731
    event.listen(Engine, "before_cursor_execute", listener)  # the app builds its own engine

    def count():
        with Session(env.engine) as s:
            return s.scalar(select(func.count()).select_from(CandleRow))

    before = count()
    statements.clear()
    for name in ("create_connection", "getaddrinfo"):  # (socket.connect itself is used by the test client's loop)
        monkeypatch.setattr(socket, name, lambda *a, **k: pytest.fail("network access"))
    try:
        assert env.get().status_code == 200
    finally:
        event.remove(Engine, "before_cursor_execute", listener)
    touching = [s for s in statements if "candles" in s]
    assert touching and all(s.lstrip().upper().startswith("SELECT") for s in touching) and count() == before


def test_the_route_is_only_a_get_and_needs_no_token(env):
    with TestClient(create_app(env.settings)) as c:
        for method in ("post", "put", "delete", "patch"):
            assert getattr(c, method)(URL).status_code == 405
        assert c.get(URL).status_code == 400  # reachable without Authorization


def test_existing_routes_are_unchanged_and_the_route_is_in_openapi(env):
    with TestClient(create_app(env.settings)) as c:
        schema = c.get("/openapi.json").json()
        health = c.get("/health")
        assert c.get("/risk/config").status_code == 200 and c.get("/audit").status_code == 401
    assert health.status_code == 200 and "market_data" in health.json()
    assert set(schema["paths"]) >= {URL, "/health", "/risk/config", "/kill-switch/engage", "/audit"}
    assert list(schema["paths"][URL]) == ["get"]
    assert {p["name"] for p in schema["paths"][URL]["get"]["parameters"]} == {
        "exchange", "symbol", "timeframe", "start_ms", "end_ms", "limit", "after"}
