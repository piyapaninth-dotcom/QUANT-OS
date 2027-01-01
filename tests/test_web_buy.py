"""The web buy (D-049): same function and risk checks as the command, never placed twice."""
import json
import re
import shutil
import subprocess
import threading
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from tests.conftest import NOW
from tests.test_paper_cli import MIN, candle, main, sm, state  # noqa: F401 - `sm` is a fixture
from tradeplat.api.main import create_app
from tradeplat.core.config import Settings
from tradeplat.db import SystemState
from tradeplat.paper import cli
from tradeplat.paper.journal_sql import SqlJournal
from tradeplat.paper.readmodel import orders_view

PAGE = Path(__file__).parents[1] / "tradeplat" / "api" / "static" / "index.html"
AUTH = {"Authorization": "Bearer op-secret"}
ORDER = {"symbol": "BTCUSDT", "stop": "99000", "target": "102000", "request_id": "request-0001"}


def app(url, now=NOW):
    trusted = (lambda: int(now.timestamp() * 1000)) if now else (lambda: None)
    return TestClient(create_app(Settings(_env_file=None, app_env="test", database_url=url,
                                          operator_token="op-secret"), trusted_time=trusted))


def count(sm):  # noqa: F811
    journal = SqlJournal.load(sm)
    return 0 if journal is None else len(orders_view(journal, frozenset()))


def test_a_buy_is_placed_once_and_fills_like_the_command(sm, migrated_db):  # noqa: F811
    with app(migrated_db) as c:
        first = c.post("/paper/orders", json=ORDER, headers=AUTH).json()
        again = c.post("/paper/orders", json=ORDER, headers=AUTH).json()
    assert first["accepted"] and "NOT filled yet" in first["messages"][-1]
    assert again["accepted"] and "already received and accepted" in again["messages"][0] and count(sm) == 3
    assert "checked at price 100000" in first["messages"][-1]
    candle(sm, 0)
    assert main(["update"], now=NOW + 2 * MIN) == 0
    statuses, trades = state(sm)
    assert statuses["entry"] == "FILLED" and [t["side"] for t in trades] == ["BUY"]


def test_the_risk_rules_refuse_and_a_repeat_stays_harmless(sm, migrated_db):  # noqa: F811
    with app(migrated_db) as c:
        too_big = ORDER | {"qty": "5"}
        first = c.post("/paper/orders", json=too_big, headers=AUTH).json()
        again = c.post("/paper/orders", json=too_big, headers=AUTH)
    assert not first["accepted"] and "REJECTED" in first["messages"][-1]
    assert not again.json()["accepted"] and "already received and REJECTED" in again.json()["messages"][0]
    assert count(sm) == 0


def test_one_id_never_carries_a_different_order_and_the_password_is_not_logged(sm, migrated_db, caplog):  # noqa: F811
    with app(migrated_db) as c:
        assert c.post("/paper/orders", json=ORDER, headers=AUTH).json()["accepted"]
        same = c.post("/paper/orders", json=ORDER | {"stop": "99000.00"}, headers=AUTH)  # same number, same order
        other = c.post("/paper/orders", json=ORDER | {"stop": "98000"}, headers=AUTH)
    assert same.json()["accepted"] and other.status_code == 409 and "different order" in other.json()["detail"]
    assert count(sm) == 3 and "op-secret" not in caplog.text


@pytest.mark.parametrize("change,headers,status", [
    ({}, {}, 401), ({}, {"Authorization": "Bearer wrong"}, 401),
    ({"stop": "-1"}, AUTH, 422), ({"stop": "1e9"}, AUTH, 422), ({"target": 102000}, AUTH, 422),
    ({"side": "SELL"}, AUTH, 422), ({"request_id": "x"}, AUTH, 422),
    ({"stop": "101000"}, AUTH, 409), ({"qty": "0"}, AUTH, 409), ({"symbol": "NOCOIN"}, AUTH, 409)])
def test_bad_requests_place_nothing(sm, migrated_db, change, headers, status):  # noqa: F811
    with app(migrated_db) as c:
        assert c.post("/paper/orders", json=ORDER | change, headers=headers).status_code == status
    assert count(sm) == 0


def test_the_emergency_stop_no_clock_and_another_site_all_refuse(sm, migrated_db):  # noqa: F811
    with app(migrated_db, now=None) as c:
        assert "trusted exchange time" in c.post("/paper/orders", json=ORDER, headers=AUTH).json()["detail"]
    with app(migrated_db) as c:
        other = AUTH | {"Origin": "http://evil.example"}
        assert c.post("/paper/orders", json=ORDER, headers=other).status_code == 403
        assert c.post("/kill-switch/engage", json={"reason": "drill"}).status_code == 200
        assert "kill switch" in c.post("/paper/orders", json=ORDER, headers=AUTH).json()["detail"]
    with sm() as s:
        assert s.get(SystemState, 1).kill_switch
    assert count(sm) == 0


def test_the_confirm_buttons_can_really_be_hidden():
    assert "[hidden] { display: none !important; }" in PAGE.read_text("utf-8")


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_the_page_builds_a_request_the_app_accepts(sm, migrated_db):  # noqa: F811
    logic = re.search(r'<script id="logic">(.*?)</script>', PAGE.read_text("utf-8"), re.S).group(1)
    script = logic + """
const t = { ask: "100000", exchange_time_ms: 0, fetched_at: "x" };
console.log(JSON.stringify([[reviewText("BTCUSDT", t, "1", "2", "", 30000), savedPrice(t, 120000),
  savedPrice(null, 0)], buyRequest("BTCUSDT", "99000", "102000", "", "op-secret", "request-0002"),
  ["0", "-1", "1e5", "abc", ""].map((x) => buyRequest("BTCUSDT", x, "102000", "", "p", "i")),
  buyRequest("BTCUSDT", "1", "2", "", "", "i"), buyRequest("BTCUSDT", "1", "2", "", "\\u0e23", "i")]));"""
    node = str(shutil.which("node"))  # our own script, on stdin
    out = subprocess.run([node, "-"], input=script, capture_output=True, text=True,  # noqa: S603
                         encoding="utf-8", check=True)
    (fresh, old, none), (url, options), bad, no_password, thai = json.loads(out.stdout)
    assert "NOT the price you will get" in fresh and "OLD" not in fresh and "OLD" in old and "No price" in none
    assert all(isinstance(x, str) for x in [*bad, no_password, thai])
    with app(migrated_db) as c:
        assert c.post(url, content=options["body"], headers=options["headers"]).json()["accepted"]


@pytest.mark.parametrize("ids", [("request-web1", "request-web1"), ("request-web1", "request-web2")])
@pytest.mark.parametrize("account", ["new", "existing"])
def test_an_overtaken_writer_cannot_place_a_second_buy(sm, migrated_db, monkeypatch, account, ids):  # noqa: F811
    """The web and the command line are separate processes: the journal, not the web's lock, must stop a double buy.
    Both open the account and stop just before buying; the first to open is then let go first."""
    if account == "existing":  # an account with no live order
        assert main(["buy", "btcusdt", "--stop", "99000", "--target", "102000", "--qty", "5"], now=NOW) == 1
    real, turn = cli._update, iter(range(2))
    arrived, go = [threading.Event(), threading.Event()], [threading.Event(), threading.Event()]

    def held(*args):
        real(*args)
        i = next(turn)
        arrived[i].set()
        assert go[i].wait(30)

    monkeypatch.setattr(cli, "_update", held)
    answers: dict[int, tuple[int, object]] = {}

    def one(i):
        with app(migrated_db) as c:  # its own app, so its own in-process lock
            r = c.post("/paper/orders", json=ORDER | {"request_id": ids[i]}, headers=AUTH)
            answers[i] = (r.status_code, r.json())

    threads = [threading.Thread(target=one, args=(i,)) for i in (0, 1)]
    for i, thread in enumerate(threads):
        thread.start()
        assert arrived[i].wait(30), answers
    for i, thread in enumerate(threads):
        go[i].set()
        thread.join(30)
    assert answers[0][0] == 409 and "another writer" in answers[0][1]["detail"], answers
    assert answers[1][0] == 200 and answers[1][1]["accepted"], answers
    assert count(sm) == 3  # one buy, and the journal still reconciles
    state(sm)
