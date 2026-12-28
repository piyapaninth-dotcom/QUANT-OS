"""The portfolio page and the two local-browser guards (D-048)."""
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from tradeplat.api.main import create_app
from tradeplat.core.config import Settings

PAGE = Path(__file__).parents[1] / "tradeplat" / "api" / "static" / "portfolio.html"


def client(url, app_env="test", **kw):
    return TestClient(create_app(Settings(_env_file=None, app_env=app_env, database_url=url,
                                          operator_token="op-secret")), **kw)


@pytest.mark.parametrize("host,status", [
    ("localhost:8000", 200), ("127.0.0.1:8000", 200), ("[::1]:8000", 200), ("evil.example:8000", 400),
    ("127.0.0.1.evil.example", 400), ("192.168.1.20:8000", 400), ("testserver", 400)])
def test_only_local_host_names_are_answered(migrated_db, host, status):
    with client(migrated_db, app_env="dev") as c:
        assert c.get("/portfolio", headers={"Host": host}).status_code == status


@pytest.mark.parametrize("origin,status", [
    (None, 200), ("http://127.0.0.1:8000", 200), ("http://evil.example", 403), ("http://127.0.0.1:9999", 403),
    ("null", 403)])
def test_another_website_cannot_engage_the_kill_switch(migrated_db, origin, status):
    headers = {"Host": "127.0.0.1:8000", **({"Origin": origin} if origin else {})}
    with client(migrated_db, app_env="dev") as c:
        assert c.post("/kill-switch/engage", json={"reason": "drill"}, headers=headers).status_code == status
        assert c.get("/health", headers={"Host": "localhost"}).json()["kill_switch"] is (status == 200)


def test_the_page_is_served_and_keeps_no_password(migrated_db):
    with client(migrated_db) as c:
        page = c.get("/portfolio")
    assert page.status_code == 200 and page.headers["cache-control"] == "no-cache"
    assert not re.search(r"localStorage|sessionStorage|document\.cookie|innerHTML|parseFloat|Number\(", page.text)


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_page_logic():
    logic = re.search(r'<script id="logic">(.*?)</script>', PAGE.read_text("utf-8"), re.S).group(1)
    script = logic + """
const answer = (seq) => ({ provenance: { journal_seq: seq, state_fingerprint: "f" + seq } });
const run = async (seqs) => {
  let n = 0;
  try { const [p] = await readBoth(async () => answer(seqs[n++])); return [p.provenance.journal_seq, n]; }
  catch (e) { return ["refused", n]; }
};
(async () => {
  const p = { provenance: answer(1).provenance, valuation: "unavailable", equity: null, cash: "0.10000000000000000001",
    positions: [{ symbol: "BTCUSDT", qty: "1", cost: "2", mark: null, value: null, unrealized_pnl: null }] };
  const r = { limits: null, events: [], drawdown_pct: null, kill_switch: false };
  console.log(JSON.stringify([await run([1, 1]), await run([1, 2, 2, 2]), await run([1, 2, 1, 2, 1, 2]),
    sections(p, r)[1][2].slice(0, 2), sections(p, r)[2][2][0]]));
})();
"""
    node = str(shutil.which("node"))  # our own script, on stdin
    out = subprocess.run([node, "-"], input=script, capture_output=True, text=True,  # noqa: S603
                         encoding="utf-8", check=True)
    same, retried, never, money, position = json.loads(out.stdout)
    assert same == [1, 2] and retried == [2, 4] and never == ["refused", 6]
    assert money == [["Equity", "unknown"], ["Cash", "0.10000000000000000001"]]
    assert position == ["BTCUSDT", "1", "2", "unknown", "unknown", "unknown", "unknown"]
