"""The Risk Center page."""
import json
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from tests.conftest import NOW
from tests.test_paper_cli import BUY, MIN, candle, main, sm  # noqa: F401 - `sm` is a fixture
from tests.test_portfolio_page import client

PAGE = Path(__file__).parents[1] / "tradeplat" / "api" / "static" / "risk.html"
AUTH = {"Authorization": "Bearer op-secret"}


def run_logic(expression: str) -> Any:
    logic = re.search(r'<script id="logic">(.*?)</script>', PAGE.read_text("utf-8"), re.S).group(1)
    node = str(shutil.which("node"))  # our own script, on stdin
    out = subprocess.run([node, "-"], input=logic + f"\nconsole.log(JSON.stringify({expression}));",  # noqa: S603
                         capture_output=True, text=True, encoding="utf-8", check=True)
    return json.loads(out.stdout)


def test_the_page_and_its_script_are_served_and_keep_no_password(migrated_db):
    with client(migrated_db) as c:
        page, script = c.get("/risk"), c.get("/static/table.js")
        assert all('href="/risk"' in c.get(u).text for u in ("/", "/portfolio"))
    assert page.status_code == 200 and page.headers["cache-control"] == "no-cache" and script.status_code == 200
    assert not re.search(r"localStorage|sessionStorage|document\.cookie|innerHTML|parseFloat|Number\(",
                         page.text + script.text)


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_what_the_stop_buttons_send(migrated_db):
    engage, thai, release, no_password, no_reason = run_logic(
        '[stopRequest(false, "", ""), stopRequest(false, "drill", "\\u0e23\\u0e2b"), '
        'stopRequest(true, "checked", "op-secret"), stopRequest(true, "checked", ""), '
        'stopRequest(true, " ", "op-secret")]')
    assert "Authorization" not in engage[1]["headers"] and "Authorization" not in thai[1]["headers"]
    assert "password" in no_password and "reason" in no_reason
    with client(migrated_db) as c:  # the app accepts exactly what the page builds
        for url, options in (engage, release):
            assert c.post(url, content=options["body"], headers=options["headers"]).status_code == 200
        assert c.get("/health").json()["kill_switch"] is False


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_page_shows_the_real_answers(sm, migrated_db):  # noqa: F811
    assert main(BUY, now=NOW) == 0
    candle(sm, 0)
    assert main(["update"], now=NOW + 2 * MIN) == 0
    with client(migrated_db) as c:
        risk, config = c.get("/paper/risk", headers=AUTH).json(), c.get("/risk/config").json()
    account, configured = run_logic(f"[accountSections({json.dumps(risk)}), configSection({json.dumps(config)})]")
    assert [row[0] for row in account[1][2]] == [name.replace("_", " ") for name in risk["limits"]]
    assert ["max drawdown pct", "10"] in configured[2]
    assert "undefined" not in json.dumps([account, configured]) and "[object" not in json.dumps(configured)


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_unknown_values_are_not_invented():
    r = {"halted": False, "integrity_blocked": False, "valuation": "unavailable", "drawdown_pct": None,
         "limits": None, "events": [], "provenance": {"as_of": "t", "journal_seq": 1}}
    account = run_logic(f"accountSections({json.dumps(r)})")
    assert account[0][2][3] == ["Drawdown %", "unknown"] and account[1][2] == [["unknown"] * 4]
