"""The Strategy Lab page and its on-request backtest. Candles are hand-written: no market or performance meaning."""
import json
import re
import shutil
import subprocess
import threading
from decimal import Decimal
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import Session

from tests.conftest import migrate
from tests.test_candle_api import BTC, WHEN, add
from tests.test_strategies_trend import zigzag
from tradeplat.api import main
from tradeplat.api.main import create_app
from tradeplat.core.config import Settings
from tradeplat.db import AuditLog, MarketSymbolRow, RiskDecisionRecord

PAGE = Path(__file__).parents[1] / "tradeplat" / "api" / "static" / "lab.html"


@pytest.fixture
def app_db(tmp_path):
    url = migrate(f"sqlite:///{tmp_path / 'a.db'}")
    with TestClient(create_app(Settings(_env_file=None, app_env="test", database_url=url))) as client:
        yield client, create_engine(url)


def seed(engine, slots):
    closes = [Decimal(str(c)) for c in zigzag(max(slots) + 1, up=0.6, down=-0.4)]
    for n in slots:
        c = closes[n]
        add(engine, [n], open=c, high=c + 1, low=c - 1, close=c, volume=Decimal(1_000_000))


def rules(engine):
    with Session(engine) as s, s.begin():
        s.add(MarketSymbolRow(exchange="binance", symbol=BTC, base_asset="BTC", quote_asset="USDT", is_trading=True,
                              tick_size=Decimal("0.01"), step_size=Decimal("0.001"), min_qty=Decimal("0.001"),
                              max_qty=Decimal(1000), min_notional=Decimal(10), source="test", fetched_at=WHEN))


def ask(client, **over):
    return client.get("/api/v1/backtest", params={"symbol": BTC, "timeframe": "1h"} | over)


def test_the_page_is_served_and_every_page_links_to_it(app_db):
    client, _ = app_db
    page = client.get("/lab")
    assert page.status_code == 200 and page.headers["cache-control"] == "no-cache"
    assert not re.search(r"localStorage|innerHTML|parseFloat|Number\(", page.text)
    assert all('href="/lab"' in client.get(u).text for u in ("/", "/markets", "/portfolio", "/risk", "/research"))


def test_refusals_say_why(app_db):
    client, engine = app_db
    assert "no trading rules" in ask(client).json()["detail"]
    rules(engine)
    seed(engine, [*range(10), *range(20, 240)])  # a gap: only the newest unbroken run counts
    assert ask(client).json()["candles"] == 220
    assert "only 0 unbroken" in ask(client, timeframe="1d").json()["detail"]
    assert ask(client, timeframe="2h").status_code == 400


def test_a_second_run_is_refused_while_one_is_running(app_db, monkeypatch):
    client, _ = app_db
    started, finish = threading.Event(), threading.Event()

    def slow(*_):
        started.set()
        finish.wait(10)
        return {}

    monkeypatch.setattr(main, "run_strategy_test", slow)
    first = threading.Thread(target=ask, args=(client,))
    first.start()
    try:
        assert started.wait(10) and ask(client).status_code == 429
    finally:
        finish.set()
        first.join()
    assert ask(client).status_code == 200  # free again


def test_a_run_reports_both_periods_and_writes_nothing(app_db, monkeypatch):
    monkeypatch.setattr("tradeplat.backtest.web.MAX_CANDLES", 500)  # the newest candles only, and a quick test
    client, engine = app_db
    rules(engine)
    seed(engine, range(600))
    r = ask(client).json()
    assert r["candles"] == 500 and r["strategy"] == "trend_following" and r["from"] < r["to"]
    assert (r["earlier"]["candles"], r["later"]["candles"]) == (300, 150)  # 70% less 50 warm-up, then 30%
    assert r["earlier"]["status"] == "verified" and r["earlier"]["metrics"]["net_return"].endswith("%")
    with Session(engine) as s:
        assert [s.scalar(select(func.count()).select_from(t)) for t in (AuditLog, RiskDecisionRecord)] == [0, 0]

    if shutil.which("node") is None:
        pytest.skip("node is not installed")
    logic = re.search(r'<script id="logic">(.*?)</script>', PAGE.read_text("utf-8"), re.S).group(1)
    script = logic + f"""
const r = {json.dumps(r)};
const bad = {{ ...r, later: {{ ...r.later, status: "failed_reconcile", metrics: null }} }};
console.log(JSON.stringify([resultTables(r), resultTables(bad)]));"""
    node = str(shutil.which("node"))  # our own script, on stdin
    out = subprocess.run([node, "-"], input=script, capture_output=True, text=True,  # noqa: S603
                         encoding="utf-8", check=True)
    good, bad = json.loads(out.stdout)
    results = good[1][2]
    assert all(line[2] == "not trusted" for line in bad[1][2][:5])  # no numbers from a failed bookkeeping check
    assert bad[1][2][-1][2] == "failed_reconcile"
    assert results[0][1:] == [r[p]["metrics"]["net_return"] for p in ("earlier", "later")]
    assert "undefined" not in out.stdout
