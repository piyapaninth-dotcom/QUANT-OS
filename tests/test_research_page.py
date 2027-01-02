"""The AI Research page."""
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine

from tests.conftest import migrate
from tests.test_candle_api import add
from tradeplat.api.main import create_app
from tradeplat.core.config import Settings

PAGE = Path(__file__).parents[1] / "tradeplat" / "api" / "static" / "research.html"


def test_the_page_is_served_and_every_page_links_to_it():
    client = TestClient(create_app())
    page = client.get("/research")
    assert page.status_code == 200 and page.headers["cache-control"] == "no-cache"
    assert not re.search(r"localStorage|innerHTML|parseFloat|Number\(", page.text)
    assert all('href="/research"' in client.get(u).text for u in ("/", "/markets", "/portfolio", "/risk"))


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_page_shows_the_real_report_and_warns_when_it_is_old(tmp_path):
    url = migrate(f"sqlite:///{tmp_path / 'a.db'}")
    add(create_engine(url), range(3))
    with TestClient(create_app(Settings(_env_file=None, app_env="test", database_url=url))) as client:
        report = client.get("/api/v1/ai/report", params={"symbol": "BTCUSDT", "timeframe": "1h"}).json()
    logic = re.search(r'<script id="logic">(.*?)</script>', PAGE.read_text("utf-8"), re.S).group(1)
    script = logic + f"""
const r = {json.dumps(report)};
console.log(JSON.stringify([reportSections(r, "1h", Date.parse(r.data_until) + 60000),
  age(r.data_until, "1h", Date.parse(r.data_until) + 7200000)]));"""
    node = str(shutil.which("node"))  # our own script, on stdin
    out = subprocess.run([node, "-"], input=script, capture_output=True, text=True,  # noqa: S603
                         encoding="utf-8", check=True)
    sections, old = json.loads(out.stdout)
    assert sections[0][2][1] == ["Up to date."] and old.startswith("OLD DATA")
    assert sections[1][2] == [[fact] for fact in report["verified_facts"]]
    assert ["PRETEND AI: no analysis was done."] in sections[4][2] and "undefined" not in out.stdout


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_a_press_that_may_cost_money_says_so():
    logic = re.search(r'<script id="logic">(.*?)</script>', PAGE.read_text("utf-8"), re.S).group(1)
    script = logic + """
console.log(JSON.stringify([["fake", "claude", undefined, "other"].map(providerView),
  failedText("x", true), failedText("x", false), failedText("x", true, 401), failedText("x", true, 409)]));"""
    node = str(shutil.which("node"))  # our own script, on stdin
    out = subprocess.run([node, "-"], input=script, capture_output=True, text=True,  # noqa: S603
                         encoding="utf-8", check=True)
    views, paid, free, wrong_password, rejected = json.loads(out.stdout)
    assert [v["paid"] for v in views] == [False, True, True, False]
    assert "paid" in views[1]["button"] and "may cost money" in views[2]["button"]
    assert "may have been charged" in paid and "charged" not in free
    assert "charged" not in wrong_password and "charged" in rejected
