"""The portfolio page and the two local-browser guards (D-048)."""
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from tests.conftest import NOW
from tests.test_paper_cli import BUY, MIN, candle, main, sm  # noqa: F401 - `sm` is a fixture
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


def test_no_page_runs_outside_code_and_every_answer_has_the_safety_headers(migrated_db):
    with client(migrated_db, raise_server_exceptions=False) as c:
        c.app.add_api_route("/crash", lambda: 1 / 0)
        assert c.get("/docs").status_code == 404 and c.get("/redoc").status_code == 404
        assert c.get("/openapi.json").status_code == 200
        refused = c.post("/kill-switch/engage", json={"reason": "drill"}, headers={"Origin": "http://evil.example"})
        others = [c.get("/audit"), c.put("/health"), c.get("/", headers={"Host": "evil.example"}), c.get("/crash")]
        assert [r.status_code for r in (refused, *others)] == [403, 401, 405, 400, 500]
        assert "op-secret" not in c.get("/openapi.json").text and migrated_db not in c.get("/openapi.json").text
        for r in (c.get("/"), c.get("/portfolio"), c.get("/health"), c.get("/nothing"), refused, *others):
            assert "default-src 'self'" in r.headers["content-security-policy"]
            assert r.headers["x-frame-options"] == "DENY" and r.headers["x-content-type-options"] == "nosniff"
            assert r.headers["referrer-policy"] == "no-referrer"
    for page in PAGE.parent.glob("*.html"):
        assert not re.search(r'(src|href)="(https?:)?//', page.read_text("utf-8"))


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
// one number per journal-stamped answer: portfolio, risk, drawdown, portfolio again
const run = async (seqs) => {
  let n = 0;
  const get = async (url) => url.endsWith("orders") || url.endsWith("trades") ? []
    : url.endsWith("correlation") ? {} : answer(seqs[n++]);
  try { const [p] = await readAll(get); return [p.provenance.journal_seq, n]; }
  catch (e) { return ["refused", n]; }
};
(async () => {
  const p = { provenance: answer(1).provenance, valuation: "unavailable", equity: null, cash: "0.10000000000000000001",
    positions: [{ symbol: "BTCUSDT", qty: "1", cost: "2", mark: null, value: null, unrealized_pnl: null }] };
  const r = { limits: null, events: [], drawdown_pct: null, kill_switch: false };
  const h = { max_drawdown_pct: "5", max_drawdown_is_lower_bound: true, peak_equity: null, unknown_points: 1,
    points: [{ at: "d1", equity: "1", drawdown_pct: "0", missing_prices: [] },
      { at: "d2", equity: null, drawdown_pct: null, missing_prices: ["BTCUSDT"] }] };
  const c = { window_days: 30, pairs: [{ symbols: ["A", "B"], correlation: null, shared_days: 3,
    reason: "not_enough_data" }] };
  const all = (orders) => sections(p, r, orders, [], h, c);
  console.log(JSON.stringify([await run([1, 1, 1, 1]), await run([1, 1, 1, 2, 2, 2, 2, 2]),
    await run([1, 1, 2, 3, 3, 3, 3]), await run([1, 2, 1, 2, 1, 2, 1, 2, 1]),
    all([])[1][2].slice(0, 2), all([])[2][2][0],
    all([{ order_id: "a", terminal_reason: null }, { order_id: "b" }])[5][2].map((x) => [x[0], x[8]]),
    [all([])[7][2][0][1], all([])[8][2][0], all([])[9][2][0]]]));
})();
"""
    node = str(shutil.which("node"))  # our own script, on stdin
    out = subprocess.run([node, "-"], input=script, capture_output=True, text=True,  # noqa: S603
                         encoding="utf-8", check=True)
    same, retried, moved, never, money, position, orders, history = json.loads(out.stdout)
    assert same == [1, 4] and retried == [2, 8] and moved == [3, 7] and never[0] == "refused"
    assert history == ["at least 5", ["d2", "unknown", "unknown", "BTCUSDT"],
                       ["A / B", "unknown", 3, "not enough data"]]
    assert orders == [["b", ""], ["a", ""]]
    assert money == [["Equity", "unknown"], ["Cash", "0.10000000000000000001"]]
    assert position == ["BTCUSDT", "1", "2", "unknown", "unknown", "unknown", "unknown"]


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_page_logic_reads_the_real_answers(sm, migrated_db):  # noqa: F811
    assert main(BUY, now=NOW) == 0
    candle(sm, 0)
    assert main(["update"], now=NOW + 2 * MIN) == 0
    urls = ["/paper/portfolio", "/paper/risk", "/paper/orders", "/paper/trades", "/paper/drawdown?timeframe=1d",
            "/paper/correlation"]
    with client(migrated_db) as c:
        answers = {u: c.get(u, headers={"Authorization": "Bearer op-secret"}).json() for u in urls}
    logic = re.search(r'<script id="logic">(.*?)</script>', PAGE.read_text("utf-8"), re.S).group(1)
    script = logic + "\nreadAll(async (u) => (" + json.dumps(answers) + ")[u])" \
        ".then((a) => console.log(JSON.stringify(sections(...a))));"
    node = str(shutil.which("node"))  # our own script, on stdin
    out = subprocess.run([node, "-"], input=script, capture_output=True, text=True,  # noqa: S603
                         encoding="utf-8", check=True)
    titles = [s[0] for s in json.loads(out.stdout)]
    assert titles[-1] == "Price correlation, last 30 days (1 = move together)"
    assert "undefined" not in out.stdout
