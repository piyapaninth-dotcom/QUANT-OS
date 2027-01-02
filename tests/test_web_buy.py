"""The web buy and sell (D-049): same functions and checks as the command, never placed twice."""
import json
import re
import shutil
import subprocess
import threading
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, event, select

from tests.conftest import NOW
from tests.test_paper_cli import MIN, candle, main, sm, state  # noqa: F401 - `sm` is a fixture
from tradeplat.api.main import create_app
from tradeplat.core.config import Settings, load_risk_config
from tradeplat.db import AuditLog, SystemState
from tradeplat.paper import cli
from tradeplat.paper.journal import JournalError
from tradeplat.paper.journal_sql import SqlJournal
from tradeplat.paper.paper_config import load_paper_config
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


def holding(sm, c):  # noqa: F811
    """A filled pretend buy, placed through the web."""
    assert c.post("/paper/orders", json=ORDER, headers=AUTH).json()["accepted"]
    candle(sm, 0)
    assert main(["update"], now=NOW + 2 * MIN) == 0


SELL = {"symbol": "BTCUSDT", "request_id": "sell-0001"}


def test_sell_all_happens_once_and_works_during_an_emergency_stop(sm, migrated_db):  # noqa: F811
    with app(migrated_db) as c:
        assert "no paper account" in c.post("/paper/sell", json=SELL, headers=AUTH).json()["detail"]
        holding(sm, c)
    with app(migrated_db, now=NOW + 2 * MIN) as c:
        assert c.post("/paper/sell", json=SELL).status_code == 401
        assert c.post("/paper/sell", json=SELL | {"qty": "1"}, headers=AUTH).status_code == 422
        assert count(sm) == 3
        assert c.post("/kill-switch/engage", json={"reason": "drill"}).status_code == 200
        first = c.post("/paper/sell", json=SELL, headers=AUTH).json()
        again = c.post("/paper/sell", json=SELL, headers=AUTH).json()
        second = c.post("/paper/sell", json=SELL | {"request_id": "sell-0002"}, headers=AUTH).json()
        other = c.post("/paper/sell", json=SELL | {"symbol": "ETHUSDT"}, headers=AUTH)
    assert "sell order placed" in first["messages"][-1] and "already received" in again["messages"][0]
    assert "already waiting" in second["messages"][-1]
    assert other.status_code == 409 and "different order" in other.json()["detail"]
    assert count(sm) == 4  # entry, stop, target, one sell
    candle(sm, 2)  # the first candle after the sell was placed
    assert main(["update"], now=NOW + 4 * MIN) == 0
    assert [t["side"] for t in state(sm)[1]] == ["BUY", "SELL"]
    with app(migrated_db, now=NOW + 4 * MIN) as c:
        assert "already received" in c.post("/paper/sell", json=SELL, headers=AUTH).json()["messages"][0]
        gone = c.post("/paper/sell", json=SELL | {"request_id": "sell-0003"}, headers=AUTH)
    assert gone.status_code == 409 and "no position" in gone.json()["detail"] and count(sm) == 4


def test_an_overtaken_writer_cannot_place_a_second_sell(sm, migrated_db, monkeypatch):  # noqa: F811
    with app(migrated_db) as c:
        holding(sm, c)
    real, reached, go = cli._update, threading.Event(), threading.Event()

    def held(*args):
        real(*args)
        if not reached.is_set():  # only the web sell waits; the command goes straight through
            reached.set()
            assert go.wait(30)

    monkeypatch.setattr(cli, "_update", held)
    answers = []

    def web():
        with app(migrated_db, now=NOW + 2 * MIN) as c:
            r = c.post("/paper/sell", json=SELL, headers=AUTH)
            answers.append((r.status_code, r.json()))

    thread = threading.Thread(target=web)
    thread.start()
    assert reached.wait(30), answers
    assert main(["sell", "BTCUSDT"], now=NOW + 2 * MIN) == 0
    go.set()
    thread.join(30)
    assert answers[0][0] == 409 and "another writer" in answers[0][1]["detail"], answers
    assert count(sm) == 4
    state(sm)


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_the_page_builds_a_sell_the_app_accepts(sm, migrated_db):  # noqa: F811
    logic = re.search(r'<script id="logic">(.*?)</script>', PAGE.read_text("utf-8"), re.S).group(1)
    script = logic + """
console.log(JSON.stringify([sellText("BTCUSDT"), sellRequest("BTCUSDT", "op-secret", "request-0009"),
  sellRequest("BTCUSDT", "", "i")]));"""
    node = str(shutil.which("node"))  # our own script, on stdin
    out = subprocess.run([node, "-"], input=script, capture_output=True, text=True,  # noqa: S603
                         encoding="utf-8", check=True)
    text, (url, options), no_password = json.loads(out.stdout)
    assert "no stop loss" in text and "password" in no_password
    with app(migrated_db) as c:
        holding(sm, c)
    with app(migrated_db, now=NOW + 2 * MIN) as c:
        assert c.post(url, content=options["body"], headers=options["headers"]).json()["accepted"]


def test_a_sell_that_fails_to_save_keeps_the_stop_and_target(sm, migrated_db):  # noqa: F811
    with app(migrated_db) as c:
        holding(sm, c)

    def fail(conn, cursor, statement, *args):
        if statement.startswith("INSERT INTO paper_journal_evidence"):  # halfway through the one transaction
            raise OSError("disk full")

    with app(migrated_db, now=NOW + 2 * MIN) as c:
        event.listen(Engine, "before_cursor_execute", fail)
        try:
            assert c.post("/paper/sell", json=SELL, headers=AUTH).status_code == 409
        finally:
            event.remove(Engine, "before_cursor_execute", fail)
        statuses = state(sm)[0]
        assert count(sm) == 3 and statuses["sl"] == statuses["tp"] == "OPEN"
        assert "sell order placed" in c.post("/paper/sell", json=SELL, headers=AUTH).json()["messages"][-1]


def test_a_slow_or_partial_sell_stays_waiting_until_it_is_done(sm, migrated_db):  # noqa: F811
    with app(migrated_db) as c:
        holding(sm, c)
    with app(migrated_db, now=NOW + 2 * MIN) as c:
        assert "NO stop loss" in c.post("/paper/sell", json=SELL, headers=AUTH).json()["messages"][-1]

    def held():
        return sum(t["side"] == "SELL" for t in state(sm)[1]), [
            o["status"] for o in orders_view(SqlJournal.load(sm), frozenset()) if o["order_id"].startswith("close:")]

    assert main(["update"], now=NOW + 9 * MIN) == 0 and held() == (0, ["OPEN"])  # no newer price: nothing happens
    candle(sm, 2, low="98000", volume="0.1")  # only 0.01 of the 0.019 can be taken; the price is under the old stop
    assert main(["update"], now=NOW + 4 * MIN) == 0 and held() == (1, ["PARTIALLY_FILLED"])
    with app(migrated_db, now=NOW + 4 * MIN) as c:
        again = c.post("/paper/sell", json=SELL | {"request_id": "sell-0002"}, headers=AUTH).json()
    assert "already waiting" in again["messages"][-1]
    candle(sm, 3)
    assert main(["update"], now=NOW + 5 * MIN) == 0 and held() == (2, ["FILLED"])


def test_the_automatic_update_fills_like_the_command_and_never_raises(sm, migrated_db, monkeypatch):  # noqa: F811
    settings = Settings(_env_file=None)
    cfg, paper = load_risk_config(settings.risk_config_path), load_paper_config(settings.paper_config_path)
    said: list[str] = []
    cli.auto_update(sm, cfg, paper, NOW, said.append)  # no account yet
    assert said == [] and count(sm) == 0
    with app(migrated_db) as c:
        assert c.post("/paper/orders", json=ORDER, headers=AUTH).json()["accepted"]
    candle(sm, 0)
    cli.auto_update(sm, cfg, paper, NOW + 2 * MIN, said.append)
    assert state(sm)[0]["entry"] == "FILLED" and said and said[0].startswith("filled: BUY")
    candle(sm, 1, low="98000")  # through the stop
    real = cli._update

    def overtaken(*args):
        raise JournalError("another writer moved the journal head")

    monkeypatch.setattr(cli, "_update", overtaken)
    cli.auto_update(sm, cfg, paper, NOW + 3 * MIN, said.append)
    assert "trying again" in said[-1] and state(sm)[0]["sl"] == "OPEN"
    monkeypatch.setattr(cli, "_update", real)
    cli.auto_update(sm, cfg, paper, NOW + 3 * MIN, said.append)
    assert state(sm)[0]["sl"] == "FILLED"


def configs():
    settings = Settings(_env_file=None)
    return load_risk_config(settings.risk_config_path), load_paper_config(settings.paper_config_path)


def test_a_half_saved_update_is_finished_later_without_doing_anything_twice(sm, migrated_db):  # noqa: F811
    with app(migrated_db) as c:
        assert c.post("/paper/orders", json=ORDER, headers=AUTH).json()["accepted"]
    candle(sm, 0)
    candle(sm, 1, low="98000")  # through the stop
    writes, said = [], []

    def fail(conn, cursor, statement, *args):
        if statement.startswith("INSERT INTO paper_journal_evidence"):
            writes.append(1)
            if len(writes) > 1:  # the first candle is saved, the second breaks halfway
                raise OSError("disk full")

    event.listen(Engine, "before_cursor_execute", fail)
    try:
        cli.auto_update(sm, *configs(), NOW + 3 * MIN, said.append)
    finally:
        event.remove(Engine, "before_cursor_execute", fail)
    assert "trying again" in said[-1] and [t["side"] for t in state(sm)[1]] == ["BUY"]
    cli.auto_update(sm, *configs(), NOW + 3 * MIN, said.append)  # rebuilt from the database, as after a restart
    done = state(sm)
    assert done[0]["sl"] == "FILLED" and [t["side"] for t in done[1]] == ["BUY", "SELL"]
    cli.auto_update(sm, *configs(), NOW + 3 * MIN, said.append)
    assert state(sm) == done


@pytest.mark.parametrize("when", ["before", "during"])
def test_an_emergency_stop_beats_a_waiting_buy(sm, migrated_db, monkeypatch, when):  # noqa: F811
    with app(migrated_db) as c:
        assert c.post("/paper/orders", json=ORDER, headers=AUTH).json()["accepted"]
    candle(sm, 0)

    def stop():
        with app(migrated_db) as c:
            assert c.post("/kill-switch/engage", json={"reason": "drill"}).status_code == 200

    if when == "before":
        stop()
    else:
        real = cli.read_candles

        def pressed_now(*args, **kwargs):  # after the update's first look at the switch
            if not cli._killed(sm):
                stop()
            return real(*args, **kwargs)

        monkeypatch.setattr(cli, "read_candles", pressed_now)
    said: list[str] = []
    cli.auto_update(sm, *configs(), NOW + 2 * MIN, said.append)
    assert state(sm) == ({"entry": "CANCELED", "sl": "CANCELED", "tp": "CANCELED"}, []) and "kill switch" in said[0]


def test_an_update_overtaken_by_a_web_sell_changes_nothing(sm, migrated_db, monkeypatch):  # noqa: F811
    with app(migrated_db) as c:
        holding(sm, c)
    candle(sm, 2, low="98000")  # the update would stop the holding out
    real, said = cli.read_candles, []

    def sold_meanwhile(*args, **kwargs):
        monkeypatch.setattr(cli, "read_candles", real)
        # its own update takes the candle first: the stop sells everything, so nothing is left to sell
        assert main(["sell", "BTCUSDT"], now=NOW + 2 * MIN) == 1
        return real(*args, **kwargs)

    monkeypatch.setattr(cli, "read_candles", sold_meanwhile)
    cli.auto_update(sm, *configs(), NOW + 3 * MIN, said.append)
    assert "trying again" in said[-1], said
    statuses, trades = state(sm)  # also checks that the journal reconciles
    assert statuses["sl"] == "FILLED" and [t["side"] for t in trades] == ["BUY", "SELL"]


def test_a_stop_that_lands_after_the_last_check_still_refuses_the_fill(sm, migrated_db, monkeypatch):  # noqa: F811
    with app(migrated_db) as c:
        assert c.post("/paper/orders", json=ORDER, headers=AUTH).json()["accepted"]
        assert c.post("/kill-switch/engage", json={"reason": "drill"}).status_code == 200
    candle(sm, 0)
    real = cli._killed
    monkeypatch.setattr(cli, "_killed", lambda sm: False)  # as if the stop arrived after the update asked
    monkeypatch.setattr(cli, "_last_stop", lambda sm: None)
    said: list[str] = []
    cli.auto_update(sm, *configs(), NOW + 2 * MIN, said.append)
    assert "trying again" in said[-1] and state(sm) == ({"entry": "OPEN", "sl": "OPEN", "tp": "OPEN"}, [])
    monkeypatch.setattr(cli, "_killed", real)
    cli.auto_update(sm, *configs(), NOW + 2 * MIN, said.append)
    assert state(sm)[0]["entry"] == "CANCELED"


def test_a_fill_that_is_being_saved_goes_first_and_the_stop_waits(sm, migrated_db):  # noqa: F811
    if not migrated_db.startswith("postgresql"):
        pytest.skip("row locks: PostgreSQL only")
    with app(migrated_db) as c:
        assert c.post("/paper/orders", json=ORDER, headers=AUTH).json()["accepted"]
    candle(sm, 0)
    saving, go, stopped = threading.Event(), threading.Event(), threading.Event()

    def hold(conn, cursor, statement, *args):  # inside the fill's transaction, after it asked about the stop
        if statement.startswith("INSERT INTO paper_journal_evidence") and not saving.is_set():
            saving.set()
            assert go.wait(30)

    with app(migrated_db) as c:
        def engage():
            assert c.post("/kill-switch/engage", json={"reason": "drill"}).status_code == 200
            stopped.set()

        event.listen(Engine, "after_cursor_execute", hold)
        try:
            update = threading.Thread(target=cli.auto_update, args=(sm, *configs(), NOW + 2 * MIN))
            update.start()
            assert saving.wait(30)
            stop = threading.Thread(target=engage)
            stop.start()
            assert not stopped.wait(2), "the stop must wait for the fill being saved"
            go.set()
            update.join(30)
            stop.join(30)
        finally:
            go.set()
            event.remove(Engine, "after_cursor_execute", hold)
    assert stopped.is_set() and state(sm)[0]["entry"] == "FILLED"
    with sm() as s:
        note = s.scalars(select(AuditLog).where(AuditLog.action == "kill_switch_engage")).one()
    assert note.detail["journal_seq"] == SqlJournal.load(sm).entries[-1].seq  # the stop came after the fill
