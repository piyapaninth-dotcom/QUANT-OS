"""GET /api/v1/markets (M2-C4c): HTTP behaviour only. Discovery rules are tested in test_markets_api.py."""
import json
import socket

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, create_engine, event, func, select, text
from sqlalchemy.orm import Session

from tests.conftest import migrate
from tests.test_candle_api import BTC, MON, H, add
from tests.test_markets_api import many, sync_only
from tradeplat.api import main as api_main
from tradeplat.api.main import create_app
from tradeplat.core.config import Settings
from tradeplat.db import CandleRow, SyncStateRow
from tradeplat.market_data.candle_api import CandleApiCode, CandleApiError

URL = "/api/v1/markets"


class Env:
    def __init__(self, tmp_path):
        self.url = migrate(f"sqlite:///{tmp_path / 'm.db'}")
        self.engine = create_engine(self.url)
        self.settings = Settings(_env_file=None, app_env="test", database_url=self.url, operator_token="op-secret")

    def get(self, **params):
        with TestClient(create_app(self.settings)) as c:
            return c.get(URL, params=params)


@pytest.fixture
def env(tmp_path):
    return Env(tmp_path)


def parse(r):
    return json.loads(r.text)


def test_an_empty_database_is_200_with_an_empty_list(env):
    r = env.get()
    assert r.status_code == 200 and r.headers["content-type"].startswith("application/json")
    body = parse(r)
    assert (body["markets"], body["count"], body["has_more"], body["next_cursor"]) == ([], 0, False, None)


def test_the_response_shape_and_the_unavailable_metadata(env):
    add(env.engine, [0, 2])
    sync_only(env.engine, "SOLUSDT")
    body = parse(env.get())
    assert set(body) == {"markets", "count", "has_more", "next_cursor", "note"} and body["count"] == 2
    btc, sol = body["markets"]
    assert btc == {"exchange": "binance", "symbol": BTC, "rules": None, "ticker": None, "timeframes": [
        {"timeframe": "1h", "latest_stored_open_ms": MON + 2 * H, "sync_state_present": False}]}
    assert sol["timeframes"] == [{"timeframe": "1h", "latest_stored_open_ms": None, "sync_state_present": True}]
    assert "not a snapshot" in body["note"]


def test_no_market_comes_from_a_configured_list(env):
    add(env.engine, [0], symbol="XRPUSDT")
    assert [m["symbol"] for m in parse(env.get())["markets"]] == ["XRPUSDT"]


def test_limits_and_the_cursor_walk_over_http_without_truncation(env):
    many(env.engine, [f"S{n:04d}USDT" for n in range(450)])
    assert parse(env.get())["count"] == 100 and parse(env.get())["has_more"] is True  # default limit
    seen, after, pages = [], None, 0
    with TestClient(create_app(env.settings)) as c:
        while True:
            params = {"limit": 200} | ({"after": after} if after else {})
            body = parse(c.get(URL, params=params))
            pages += 1
            seen += [m["symbol"] for m in body["markets"]]
            if not body["has_more"]:
                break
            after = body["next_cursor"]
    assert pages == 3 and seen == [f"S{n:04d}USDT" for n in range(450)]


@pytest.mark.parametrize("params, error", [
    ({"limit": "0"}, "LIMIT_OUT_OF_RANGE"), ({"limit": "201"}, "LIMIT_OUT_OF_RANGE"),
    ({"limit": "abc"}, "LIMIT_OUT_OF_RANGE"), ({"limit": "true"}, "LIMIT_OUT_OF_RANGE"),
    ({"limit": "-1"}, "LIMIT_OUT_OF_RANGE"), ({"limit": ""}, "LIMIT_OUT_OF_RANGE"),
    ({"after": "BTCUSDT"}, "INVALID_CURSOR"), ({"after": "kraken:BTCUSDT"}, "INVALID_CURSOR"),
    ({"after": "binance:x' OR '1'='1"}, "INVALID_CURSOR"), ({"after": ""}, "INVALID_CURSOR"),
])
def test_bad_input_is_a_400_with_a_stable_body_never_a_422(env, params, error):
    r = env.get(**params)
    assert r.status_code == 400 and set(parse(r)) == {"error", "detail"} and parse(r)["error"] == error


def test_errors_do_not_echo_the_query_or_leak_internals(env):
    r = env.get(after="binance:x'; DROP TABLE candles;--")
    assert r.status_code == 400
    for leak in ("DROP", "sqlite", "m.db", "op-secret", "Traceback", "SELECT"):
        assert leak not in r.text


def test_an_unreadable_database_is_a_503_without_sql_or_paths(env):
    with env.engine.begin() as conn:
        conn.execute(text("DROP TABLE sync_state"))
    r = env.get()
    assert r.status_code == 503 and parse(r) == {"error": "DATABASE_UNAVAILABLE", "detail": parse(r)["detail"]}
    for leak in ("sync_state", "sqlite", "m.db", "OperationalError", "SELECT"):
        assert leak not in r.text


def test_the_route_maps_a_reader_database_error_to_503(env, monkeypatch):
    def dead(*a, **k):
        raise CandleApiError(CandleApiCode.DATABASE_UNAVAILABLE, "the database could not be read")

    monkeypatch.setattr(api_main, "read_markets_page", dead)
    assert env.get().status_code == 503


def test_the_route_reads_only_stores_nothing_and_opens_no_socket(env, monkeypatch):
    add(env.engine, [0])
    sync_only(env.engine, "SOLUSDT")
    statements = []
    listener = lambda c, cur, stmt, p, ctx, many_: statements.append(stmt)  # noqa: E731

    def counts():
        with Session(env.engine) as s:
            return tuple(s.scalar(select(func.count()).select_from(m)) for m in (CandleRow, SyncStateRow))

    before = counts()
    for name in ("create_connection", "getaddrinfo"):
        monkeypatch.setattr(socket, name, lambda *a, **k: pytest.fail("network access"))
    event.listen(Engine, "before_cursor_execute", listener)
    try:
        assert env.get().status_code == 200
    finally:
        event.remove(Engine, "before_cursor_execute", listener)
    touching = [s for s in statements if "candles" in s or "sync_state" in s]
    assert touching and all(s.lstrip().upper().startswith("SELECT") for s in touching) and counts() == before


def test_only_get_is_allowed_and_no_token_is_needed(env):
    with TestClient(create_app(env.settings)) as c:
        for method in ("post", "put", "delete", "patch"):
            assert getattr(c, method)(URL).status_code == 405
        assert c.get(URL).status_code == 200


def test_the_candles_route_and_the_other_routes_are_unchanged_and_openapi_lists_markets(env):
    add(env.engine, [0, 1])
    with TestClient(create_app(env.settings)) as c:
        schema = c.get("/openapi.json").json()
        assert c.get("/api/v1/candles", params={"exchange": "binance", "symbol": BTC, "timeframe": "1h",
                                                "start_ms": MON}).status_code == 200
        assert c.get("/api/v1/candles").status_code == 400
        assert c.get("/health").status_code == 200 and c.get("/audit").status_code == 401
    assert set(schema["paths"]) >= {URL, "/api/v1/candles", "/health", "/risk/config", "/audit"}
    assert list(schema["paths"][URL]) == ["get"]
    assert {p["name"] for p in schema["paths"][URL]["get"]["parameters"]} == {"limit", "after"}


def test_a_non_advancing_seek_is_a_503_with_a_sanitized_body(env, monkeypatch):
    from tradeplat.market_data import markets_api
    add(env.engine, [0])
    monkeypatch.setattr(markets_api, "_seek", lambda conn, last: ("binance", "AAAUSDT"))
    r = env.get()
    assert r.status_code == 503 and parse(r)["error"] == "READ_INVARIANT_VIOLATED"
    for leak in ("SELECT", "candles", "sqlite", "m.db", "AAAUSDT", "Traceback"):
        assert leak not in r.text


def test_stored_metadata_is_served_as_plain_strings_with_freshness_not_evaluated(env):
    from decimal import Decimal

    from tests.test_markets_api import store
    from tests.test_metadata_policy import sym, tick
    add(env.engine, [0])
    store(env.engine, [sym(tick_size=Decimal("0.00000001"))], [tick(bid=None, ask=None)])
    m = parse(env.get())["markets"][0]
    assert m["rules"]["tick_size"] == "0.00000001" and m["rules"]["source"] == "binance:spot:rest"
    assert m["ticker"]["freshness"] == "NOT_EVALUATED" and m["ticker"]["bid"] is None
    assert m["ticker"]["last_price"] == "100" and isinstance(m["ticker"]["exchange_time_ms"], int)
