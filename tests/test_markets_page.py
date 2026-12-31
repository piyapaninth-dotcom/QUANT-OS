"""The Markets page."""
import json
import re
import shutil
import subprocess
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from tests.conftest import migrate
from tests.test_candle_api import add
from tradeplat.api.main import create_app
from tradeplat.core.config import Settings
from tradeplat.db import TickerRow

PAGE = Path(__file__).parents[1] / "tradeplat" / "api" / "static" / "markets.html"


def run_logic(script: str) -> Any:
    logic = re.search(r'<script id="logic">(.*?)</script>', PAGE.read_text("utf-8"), re.S).group(1)
    node = str(shutil.which("node"))  # our own script, on stdin
    out = subprocess.run([node, "-"], input=logic + "\n" + script, capture_output=True,  # noqa: S603
                         text=True, encoding="utf-8", check=True)
    return json.loads(out.stdout)


def test_the_page_is_served_and_every_page_links_to_it(tmp_path):
    client = TestClient(create_app())
    page = client.get("/markets")
    assert page.status_code == 200 and page.headers["cache-control"] == "no-cache"
    assert not re.search(r"localStorage|innerHTML|parseFloat|Number\(", page.text)
    assert all('href="/markets"' in client.get(u).text for u in ("/", "/portfolio", "/risk"))


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_page_shows_the_real_answer(tmp_path):
    url = migrate(f"sqlite:///{tmp_path / 'm.db'}")
    engine = create_engine(url)
    add(engine, range(2))
    add(engine, range(2), symbol="ETHUSDT")
    with Session(engine) as s, s.begin():
        s.add(TickerRow(exchange="binance", symbol="BTCUSDT", last_price=Decimal("100000.12345678"),
                        volume_24h=Decimal("5"), quote_volume_24h=Decimal("500000"),
                        price_change_pct_24h=Decimal("1.5"), source="made-up",
                        fetched_at=datetime(2026, 1, 1, tzinfo=UTC)))
    with TestClient(create_app(Settings(_env_file=None, app_env="test", database_url=url))) as client:
        answer = client.get("/api/v1/markets?limit=200").json()
    btc, eth = run_logic(f"console.log(JSON.stringify(marketSection({json.dumps(answer['markets'])}, '', "
                         "Date.parse('2026-01-01T03:00:00Z'))[2]));")
    assert btc == ["BTCUSDT", "100000.12345678", "+1.5%", "500000", "unknown", "unknown", "OLD: 3 h ago", "unknown"]
    assert eth == ["ETHUSDT", "none saved", "unknown", "unknown", "unknown", "unknown", "never", "unknown"]


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_every_page_of_markets_is_read_and_search_filters():
    out = run_logic("""
const urls = [];
const get = async (url) => { urls.push(url); return urls.length === 1
  ? { markets: [{ symbol: "BTCUSDT" }], next_cursor: "binance:BTCUSDT" }
  : { markets: [{ symbol: "ETHUSDT" }], next_cursor: null }; };
readMarkets(get).then((m) => console.log(JSON.stringify([urls[1], marketSection(m, " eth ", 0)[2].map((r) => r[0]),
  [change("-2"), change("0.00"), change(null)]])));""")
    assert out == ["/api/v1/markets?limit=200&after=binance%3ABTCUSDT", ["ETHUSDT"], ["-2%", "0.00%", "unknown"]]
