"""The market_data section of /health (M2-C3c). Trusted time is injected; the default supplies none."""
import ast
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, func, select
from sqlalchemy.orm import Session

from tests.conftest import migrate
from tests.test_freshness_repository import BTC, DUR, ETH, MON, put
from tradeplat.api import main as api_main
from tradeplat.api.main import create_app
from tradeplat.core.config import ROOT, Settings
from tradeplat.core.timeframes import Timeframe
from tradeplat.db import CandleRow, SyncStateRow
from tradeplat.market_data import health as health_mod
from tradeplat.market_data.freshness_repository import FreshnessReadError
from tradeplat.market_data.health import HEALTH_SERIES, no_trusted_time
from tradeplat.market_data.ingestion_plan import DEFAULT_PLAN
from tradeplat.market_data.models import Exchange
from tradeplat.market_data.trusted_clock import ClockRefusal

H1 = Timeframe.H1
H = DUR[H1]
BTC_H1 = (Exchange.BINANCE, BTC, H1)
NOW = MON + 10 * H + 2_000  # the candle opening at MON + 9H has just closed (settle included)
OLD_KEYS = {"status", "db", "mode", "live_trading_enabled", "kill_switch", "risk_config_sha256", "time"}


class Env:
    def __init__(self, tmp_path, trusted=no_trusted_time):
        self.url = migrate(f"sqlite:///{tmp_path / 'h.db'}")
        self.engine = create_engine(self.url)
        self.settings = Settings(_env_file=None, app_env="test", database_url=self.url, operator_token="op-secret")
        self.trusted = trusted

    def get(self, **kw):
        with TestClient(create_app(self.settings, **kw)) as c:
            return c.get("/health")

    def market(self, trusted=None):
        r = self.get(trusted_time=trusted or self.trusted)
        assert r.status_code == 200
        return r.json()["market_data"]


@pytest.fixture
def env(tmp_path):
    return Env(tmp_path)


def entry(md, symbol=BTC, tf="1h"):
    (e,) = [s for s in md["series"] if s["symbol"] == symbol and s["timeframe"] == tf]
    return e


# --- compatibility ---

def test_every_existing_field_is_kept_and_the_response_is_still_200_and_ok(env):
    r = env.get()
    body = r.json()
    assert r.status_code == 200 and OLD_KEYS <= set(body) and set(body) - OLD_KEYS == {"market_data"}
    assert body["status"] == "ok" and body["db"] is True and body["mode"] == "PAPER"
    assert body["live_trading_enabled"] is False and body["kill_switch"] is False


def test_the_default_provider_supplies_no_trusted_time():
    assert no_trusted_time() is None
    assert create_app.__defaults__ is not None and no_trusted_time in create_app.__defaults__


# --- no trusted time: everything is UNKNOWN ---

def test_without_trusted_time_every_series_is_unknown_and_nothing_is_fresh(env):
    put(env.engine, BTC_H1, 8, 9)
    md = env.market()
    assert md["checked"] is True and md["trusted_time"] is False and md["trusted_time_reason"] == "NOT_AVAILABLE"
    assert md["summary"] == {"FRESH": 0, "STALE": 0, "MISSING": 0, "UNKNOWN": 16}
    assert {s["state"] for s in md["series"]} == {"UNKNOWN"}
    assert {s["reason"] for s in md["series"]} == {"NO_TRUSTED_TIME"}
    assert entry(md)["latest_stored_open_ms"] == MON + 9 * H and entry(md)["expected_open_ms"] is None


def test_all_sixteen_configured_series_are_reported_in_the_ingestion_plan_order(env):
    md = env.market()
    assert HEALTH_SERIES == DEFAULT_PLAN
    assert [(s["exchange"], s["symbol"], s["timeframe"]) for s in md["series"]] == [
        (e.value, sym, tf.value) for e, sym, tf in DEFAULT_PLAN] and len(md["series"]) == 16


# --- injected trusted time ---

def test_with_trusted_time_fresh_stale_and_missing_are_reported(env):
    put(env.engine, BTC_H1, 8, 9)  # newest is MON + 9H: lag 0
    put(env.engine, (Exchange.BINANCE, ETH, H1), 5, 7)  # newest MON + 7H: lag 2
    md = env.market(lambda: NOW)
    assert md["trusted_time"] is True and md["trusted_time_reason"] is None
    fresh, stale, missing = entry(md), entry(md, ETH), entry(md, BTC, "4h")
    assert (fresh["state"], fresh["lag_candles"], fresh["lag_ms"]) == ("FRESH", 0, 0)
    assert fresh["expected_open_ms"] == MON + 9 * H
    assert (stale["state"], stale["reason"], stale["lag_candles"], stale["lag_ms"]) == (
        "STALE", "BEYOND_TOLERANCE", 2, 2 * H)
    assert (missing["state"], missing["reason"]) == ("MISSING", "NO_CANDLE_STORED")
    assert md["summary"] == {"FRESH": 1, "STALE": 1, "MISSING": 14, "UNKNOWN": 0}


def test_the_tolerance_boundary_is_exact_through_the_api(env):
    put(env.engine, BTC_H1, 8)  # one candle behind the newest closed one (slot 9)
    assert entry(env.market(lambda: NOW))["state"] == "FRESH"  # equality with the tolerance of 1 is fresh
    assert entry(env.market(lambda: NOW + H))["state"] == "STALE"  # now two behind
    assert entry(env.market(lambda: NOW - 1))["state"] == "FRESH"  # slot 9 not closed yet one ms earlier: lag 0


def test_a_candle_newer_than_the_newest_closed_one_is_unknown_never_fresh(env):
    put(env.engine, BTC_H1, 9, 10)  # slot 10 is still forming at NOW
    e = entry(env.market(lambda: NOW))
    assert (e["state"], e["reason"]) == ("UNKNOWN", "FUTURE_CANDLE")


@pytest.mark.parametrize("refusal", list(ClockRefusal), ids=lambda r: r.value)
def test_a_clock_refusal_is_reported_and_every_series_is_unknown(env, refusal):
    put(env.engine, BTC_H1, 9)
    md = env.market(lambda: refusal)
    assert (md["trusted_time"], md["trusted_time_reason"]) == (False, refusal.value)
    assert {s["state"] for s in md["series"]} == {"UNKNOWN"} and entry(md)["reason"] == refusal.value


@pytest.mark.parametrize("bad", [True, False, -5, 1.5, "now"])
def test_an_invalid_trusted_time_is_never_trusted(env, bad):
    md = env.market(lambda: bad)
    assert (md["trusted_time"], md["trusted_time_reason"]) == (False, "INVALID_TRUSTED_TIME")
    assert {s["state"] for s in md["series"]} == {"UNKNOWN"}


def test_a_failing_provider_does_not_break_health_and_is_not_trusted_time(env):
    def broken():
        raise RuntimeError("secret provider detail")

    r = env.get(trusted_time=broken)
    md = r.json()["market_data"]
    assert r.status_code == 200 and (md["trusted_time"], md["trusted_time_reason"]) == (False, "PROVIDER_ERROR")
    assert "secret provider detail" not in r.text


# --- storage inconsistency overrides a fresh-looking candle ---

@pytest.mark.parametrize("kwargs, reason", [
    ({"present": False}, "STORAGE_MISSING_SYNC_STATE"),
    ({"sync": MON + 12 * H}, "STORAGE_SYNC_AHEAD_OF_CANDLES"),
    ({"sync": MON + 2 * H}, "STORAGE_CANDLES_AHEAD_OF_SYNC"),
    ({"sync": None}, "STORAGE_SYNC_HIGH_WATER_NULL"),
])
def test_every_storage_mismatch_is_unknown_even_with_a_fresh_candle_and_trusted_time(env, kwargs, reason):
    put(env.engine, BTC_H1, 8, 9, **kwargs)  # the newest candle IS the newest closed one
    e = entry(env.market(lambda: NOW))
    assert (e["state"], e["reason"]) == ("UNKNOWN", reason)
    assert e["latest_stored_open_ms"] == MON + 9 * H and e["expected_open_ms"] is None and e["lag_candles"] is None


def test_a_series_with_no_candle_and_no_sync_row_is_missing_only_when_time_is_trusted(env):
    assert entry(env.market(lambda: NOW))["state"] == "MISSING"
    assert entry(env.market())["state"] == "UNKNOWN"


# --- freshness is not completeness ---

def test_a_recent_hole_is_never_fresh(env):
    put(env.engine, BTC_H1, 1, 9)  # slots 2..8 are missing
    md = env.market(lambda: NOW)
    assert (entry(md)["state"], entry(md)["reason"], entry(md)["missing_recent"]) == ("UNKNOWN", "RECENT_GAPS", 7)
    assert md["completeness"] == health_mod.COMPLETENESS


@pytest.mark.parametrize("skipped,state,missing", [((), "FRESH", 0), ((-490,), "UNKNOWN", 1)])
def test_the_gap_window_is_the_last_500_candles(env, skipped, state, missing):
    put(env.engine, BTC_H1, -600, *(n for n in range(-490, 10) if n not in skipped))  # -599..-491 are older
    e = entry(env.market(lambda: NOW))
    assert (e["state"], e["missing_recent"]) == (state, missing)


# --- failures ---

def test_when_the_database_is_unavailable_market_data_is_unchecked_and_no_query_is_made(env, monkeypatch):
    monkeypatch.setattr(api_main, "db_ok", lambda s: False)
    monkeypatch.setattr(health_mod, "read_storage_facts", lambda *a, **k: pytest.fail("no market-data query"))
    r = env.get()
    body = r.json()
    assert r.status_code == 200 and body["status"] == "degraded" and body["db"] is False
    assert body["market_data"] == {"checked": False, "reason": "DATABASE_UNAVAILABLE",
                                   "completeness": health_mod.NOT_CHECKED}


def test_a_failed_market_data_read_leaves_the_top_level_status_and_http_code_alone(env, monkeypatch):
    def boom(*a, **k):
        raise FreshnessReadError("OperationalError")

    monkeypatch.setattr(health_mod, "read_storage_facts", boom)
    r = env.get()
    body = r.json()
    assert r.status_code == 200 and body["status"] == "ok" and body["db"] is True
    assert body["market_data"]["checked"] is False and body["market_data"]["reason"] == "MARKET_DATA_READ_FAILED"
    assert "OperationalError" not in r.text


# --- safety ---

def test_no_secret_path_or_sql_appears_in_the_response(env):
    put(env.engine, BTC_H1, 9)
    text = env.get(trusted_time=lambda: NOW).text
    for leak in ("op-secret", "sqlite", "h.db", "SELECT", "FROM candles", str(env.url)):
        assert leak not in text, leak
    json.loads(text)


def test_health_writes_no_market_data_and_only_reads_the_market_tables(env):
    put(env.engine, BTC_H1, 9)
    statements = []
    listener = lambda conn, cursor, statement, params, context, many: statements.append(statement)  # noqa: E731
    event.listen(env.engine, "before_cursor_execute", listener)
    try:
        before = _counts(env.engine)
        env.get(trusted_time=lambda: NOW)
        assert _counts(env.engine) == before
    finally:
        event.remove(env.engine, "before_cursor_execute", listener)
    touching = [s for s in statements if "candles" in s or "sync_state" in s]
    assert touching and all(s.lstrip().upper().startswith("SELECT") for s in touching)


def _counts(engine):
    with Session(engine) as s:
        return tuple(s.scalar(select(func.count()).select_from(m)) for m in (CandleRow, SyncStateRow))


def test_the_response_is_deterministic_apart_from_the_existing_time_field(env):
    put(env.engine, BTC_H1, 8, 9)
    a, b = env.get(trusted_time=lambda: NOW).json(), env.get(trusted_time=lambda: NOW).json()
    a.pop("time"), b.pop("time")
    assert a == b


def test_the_health_module_has_no_network_lease_gate_worker_clock_or_write_dependencies():
    source = Path(ROOT, "tradeplat", "market_data", "health.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported |= {a.name for a in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module)
    banned = ("httpx", "requests", "threading", "asyncio", "tradeplat.market_data.providers",
              "tradeplat.market_data.lease", "tradeplat.market_data.backfill", "tradeplat.market_data.ingestion",
              "tradeplat.market_data.repository", "tradeplat.market_data.closure")
    assert not any(m.startswith(banned) for m in imported), imported
    for word in ("utcnow", "time.", "datetime", ".add(", ".commit(", "app.state"):
        assert word not in source, word
