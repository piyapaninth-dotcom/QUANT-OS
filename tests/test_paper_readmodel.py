"""Read-only paper views over the SQL journal and their API endpoints (M5-G4-C-J7)."""
# ruff: noqa: E501
from decimal import Decimal as D

from fastapi.testclient import TestClient

from tests.conftest import NOW
from tests.test_paper_exchange_journal import BAR0, H, submit
from tests.test_paper_journal_sql import sql_make
from tests.test_paper_numeric import _bar
from tradeplat.api.main import create_app
from tradeplat.core.config import Settings
from tradeplat.paper.readmodel import orders_view, reconciliation, trades_view

AUTH = {"Authorization": "Bearer op-secret"}


def test_views_reflect_the_journal_and_reconcile(cfg, migrated_db):
    ex, j, sm, g = sql_make(cfg, migrated_db)
    submit(ex)
    orders = orders_view(j, frozenset())
    assert {o["order_id"] for o in orders} == set(ex.orders) and trades_view(j) == []
    rec = reconciliation(j, frozenset())
    assert rec["reconciled"] and rec["cash"] == str(ex.cash) and rec["journal_seq"] == len(j.entries)
    assert D(rec["cash"]) == D(10_000) or D(rec["cash"]) > 0


def test_api_serves_the_views_behind_the_operator_token(cfg, migrated_db):
    ex, j, sm, g = sql_make(cfg, migrated_db)
    submit(ex)
    s = Settings(_env_file=None, app_env="test", database_url=migrated_db, operator_token="op-secret")
    with TestClient(create_app(s)) as c:
        assert c.get("/paper/orders").status_code == 401
        assert {o["order_id"] for o in c.get("/paper/orders", headers=AUTH).json()} == set(ex.orders)
        oid = next(iter(ex.orders))
        assert c.get(f"/paper/orders/{oid}", headers=AUTH).json()["order_id"] == oid
        assert c.get("/paper/orders/nope", headers=AUTH).status_code == 404
        assert c.get("/paper/trades", headers=AUTH).json() == []
        assert c.get("/paper/reconciliation", headers=AUTH).json()["reconciled"] is True


def test_the_api_reports_404_when_no_journal_exists(db_url):
    s = Settings(_env_file=None, app_env="test", database_url=db_url, operator_token="op-secret")
    with TestClient(create_app(s)) as c:
        assert c.get("/paper/trades", headers=AUTH).status_code == 404


def test_a_full_lifecycle_reconciles_and_lists_every_fill(cfg, migrated_db):
    ex, j, sm, g = sql_make(cfg, migrated_db)
    submit(ex)
    ex.on_bar(_bar(0, *BAR0))
    ex.close_position("BTCUSDT", NOW + 2 * H, action_id="m1", actor="ops")
    ex.on_bar(_bar(2, "100800", "101000", "100500", "100900"))
    trades, rec = trades_view(j), reconciliation(j, frozenset())
    assert [t["fill_id"] for t in trades] == [f.fill_id for f in ex.fills] and len(trades) >= 2
    assert rec["reconciled"] and rec["positions"] == {} and rec["cash"] == str(ex.cash)
    assert D(rec["fees_total"]) == sum((f.fee for f in ex.fills), D(0))
