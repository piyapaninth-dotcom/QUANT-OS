"""Failure drills (M10): what the app says and keeps when the database fails."""
# ruff: noqa: F811
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event
from sqlalchemy.engine import Engine
from sqlalchemy.exc import OperationalError

from tests.conftest import NOW
from tests.test_paper_cli import BUY, MIN, candle, main, sm, state  # noqa: F401 - `sm` is a fixture
from tradeplat.api.main import create_app
from tradeplat.core.config import Settings
from tradeplat.paper.journal_sql import SqlJournal
from tradeplat.paper.readmodel import orders_view

TOKEN = {"Authorization": "Bearer op-secret"}


def down(*_):
    raise OperationalError("drill", {}, Exception("database is down"))


@pytest.fixture
def app_client(migrated_db):
    app = create_app(Settings(_env_file=None, app_env="test", database_url=migrated_db, operator_token="op-secret"))
    with TestClient(app, raise_server_exceptions=False) as c:
        yield c, app.state.sessions.kw["bind"]


@pytest.mark.parametrize("engaged_before,route", [(False, "/kill-switch/engage"), (True, "/kill-switch/release")])
def test_a_stop_or_release_that_cannot_be_saved_is_not_reported_as_done(app_client, engaged_before, route):
    c, engine = app_client
    if engaged_before:
        assert c.post("/kill-switch/engage", json={"reason": "before"}).status_code == 200
    event.listen(engine, "commit", down)
    assert c.post(route, json={"reason": "drill"}, headers=TOKEN).status_code == 500
    event.remove(engine, "commit", down)
    assert c.get("/health").json()["kill_switch"] is engaged_before
    assert c.post(route, json={"reason": "again"}, headers=TOKEN).status_code == 200  # no restart needed


def test_with_the_database_down_nothing_is_reported_and_it_recovers(app_client):
    c, engine = app_client
    urls = ["/api/v1/markets", "/api/v1/candles?exchange=binance&symbol=BTCUSDT&timeframe=1m&start_ms=0",
            "/paper/correlation", "/audit"]
    event.listen(engine, "before_cursor_execute", down)
    health = c.get("/health").json()
    assert (health["status"], health["db"], health["kill_switch"]) == ("degraded", False, None)
    for url in urls:
        reply = c.get(url, headers=TOKEN)
        assert reply.status_code >= 500 and "drill" not in reply.text and "database is down" not in reply.text, url
    event.remove(engine, "before_cursor_execute", down)
    assert [c.get(url, headers=TOKEN).status_code for url in urls] == [200] * len(urls)


@pytest.fixture
def break_sql():
    """Fail every statement that starts with the given text, in every engine, until the test ends."""
    hooks = []

    def start(prefix):
        def hook(conn, cursor, statement, *_):
            if statement.startswith(prefix):
                down()

        event.listen(Engine, "before_cursor_execute", hook)
        hooks.append(hook)
        return lambda: event.remove(Engine, "before_cursor_execute", hooks.pop())

    yield start
    for hook in hooks:
        event.remove(Engine, "before_cursor_execute", hook)


def test_a_buy_the_journal_cannot_save_leaves_nothing_and_can_be_repeated(sm, break_sql, capsys):
    main(BUY, now=NOW)  # creates the account; cancelled so that a second buy is allowed
    main(["cancel", orders_view(SqlJournal.load(sm), frozenset())[0]["order_id"]], now=NOW)
    before = state(sm)
    restore = break_sql("INSERT INTO paper_journal")
    capsys.readouterr()
    assert main(BUY, now=NOW) == 1 and "refused" in capsys.readouterr().out
    assert state(sm) == before
    restore()
    assert main(BUY, now=NOW) == 0


def test_a_lost_audit_note_says_the_order_is_recorded(sm, break_sql, capsys):
    main(BUY, now=NOW)
    candle(sm, 1)
    main(["update"], now=NOW + 2 * MIN)
    break_sql("INSERT INTO audit_log")
    capsys.readouterr()
    assert main(["sell", "BTCUSDT"], now=NOW + 2 * MIN) == 0
    out = capsys.readouterr().out
    assert "IS recorded" in out and "sell order placed" in out and "refused" not in out
    assert len(state(sm)[0]) == 4  # entry, stop, target and exactly one sell
    main(["sell", "BTCUSDT"], now=NOW + 2 * MIN)  # the operator repeats it anyway
    assert len(state(sm)[0]) == 4
