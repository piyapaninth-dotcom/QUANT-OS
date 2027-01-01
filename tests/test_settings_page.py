"""The Settings page and the setup route behind it."""
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from tests.test_portfolio_page import client

PAGE = Path(__file__).parents[1] / "tradeplat" / "api" / "static" / "settings.html"


def test_the_page_is_served_and_every_page_links_to_it(migrated_db):
    with client(migrated_db) as c:
        page = c.get("/settings")
        others = ("/", "/overview", "/markets", "/portfolio", "/risk", "/research", "/lab")
        assert all('href="/settings"' in c.get(u).text for u in others)
    assert page.status_code == 200 and page.headers["cache-control"] == "no-cache"
    assert not re.search(r"localStorage|innerHTML|parseFloat|Number\(", page.text)


def test_the_setup_route_gives_no_secret(migrated_db):
    with client(migrated_db) as c:
        reply = c.get("/api/v1/system/status")
    body = reply.json()
    assert set(body) == {"mode", "live_trading_enabled", "ai_provider", "operator_password_set", "paper"}
    assert body["operator_password_set"] is True and body["live_trading_enabled"] is False
    assert body["paper"]["mode"] == "PAPER"
    assert "op-secret" not in reply.text and migrated_db not in reply.text


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_page_shows_the_real_answers(migrated_db):
    with client(migrated_db) as c:
        status, health = c.get("/api/v1/system/status").json(), c.get("/health").json()
    logic = re.search(r'<script id="logic">(.*?)</script>', PAGE.read_text("utf-8"), re.S).group(1)
    script = logic + f"console.log(JSON.stringify(settingsSections({json.dumps(status)}, {json.dumps(health)})));"
    node = str(shutil.which("node"))  # our own script, on stdin
    out = subprocess.run([node, "-"], input=script, capture_output=True, text=True,  # noqa: S603
                         encoding="utf-8", check=True)
    app, paper, now, stored = json.loads(out.stdout)
    assert ["Operator password", "set"] in app[2] and ["mode", "PAPER"] in paper[2]
    assert len(stored[2]) == len(health["market_data"]["series"]) and "undefined" not in out.stdout
