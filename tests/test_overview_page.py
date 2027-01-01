"""The Overview page."""
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from tests.conftest import NOW
from tests.test_paper_cli import BUY, MIN, candle, main, sm  # noqa: F401 - `sm` is a fixture
from tests.test_portfolio_page import client

PAGE = Path(__file__).parents[1] / "tradeplat" / "api" / "static" / "overview.html"
AUTH = {"Authorization": "Bearer op-secret"}
LOGIC = re.search(r'<script id="logic">(.*?)</script>', PAGE.read_text("utf-8"), re.S).group(1)


def test_the_page_is_served_keeps_no_password_and_every_page_links_to_it(migrated_db):
    with client(migrated_db) as c:
        page = c.get("/overview")
        others = ("/", "/markets", "/portfolio", "/risk", "/research", "/lab")
        assert all('href="/overview"' in c.get(u).text for u in others)
    assert page.status_code == 200 and page.headers["cache-control"] == "no-cache"
    assert not re.search(r"localStorage|sessionStorage|document\.cookie|innerHTML|parseFloat", page.text)
    assert "Number(" not in LOGIC  # only the chart drawing converts, never a shown amount


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_page_shows_the_real_answers_unchanged(sm, migrated_db):  # noqa: F811
    assert main(BUY, now=NOW) == 0
    candle(sm, 0)
    assert main(["update"], now=NOW + 2 * MIN) == 0
    with client(migrated_db) as c:
        urls = ("/paper/portfolio", "/paper/risk", "/paper/trades", "/paper/drawdown?timeframe=1d")
        answers = {u: c.get(u, headers=AUTH).json() for u in urls}
        markets = c.get("/api/v1/markets").json()["markets"]
    script = LOGIC + f"""
const answers = {json.dumps(answers)};
readAll((u) => Promise.resolve(answers[u])).then(([p, r, trades]) => console.log(JSON.stringify(
  [sections(p, r, trades), coinSection({json.dumps(markets)}, Date.now())])));"""
    node = str(shutil.which("node"))  # our own script, on stdin
    out = subprocess.run([node, "-"], input=script, capture_output=True, text=True,  # noqa: S603
                         encoding="utf-8", check=True)
    account, coins = json.loads(out.stdout)
    assert account[0][2][0] == ["Account value", answers["/paper/portfolio"]["equity"]]
    assert account[2][2][0][0] == "BTCUSDT" and len(account[3][2]) == 1
    assert coins[2][0][0] == "BTCUSDT" and "undefined" not in out.stdout


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_mixed_journal_entries_show_nothing_and_skipped_days_are_said():
    script = LOGIC + """
const answer = (seq) => ({ provenance: { journal_seq: seq, state_fingerprint: "f" } });
readAll((u) => Promise.resolve(answer(u === "/paper/drawdown?timeframe=1d" ? 2 : 1)))
  .catch((e) => console.log(JSON.stringify([e.message, curveNote(0), curveNote(3)])));"""
    node = str(shutil.which("node"))  # our own script, on stdin
    out = subprocess.run([node, "-"], input=script, capture_output=True, text=True,  # noqa: S603
                         encoding="utf-8", check=True)
    refused, whole, gappy = json.loads(out.stdout)
    assert "changed" in refused and "WARNING" not in whole and "3 day(s) have no saved price" in gappy
