"""Drawdown history and correlation (D-047). Expected numbers are worked out by hand."""
from datetime import timedelta
from decimal import Decimal as D

import pytest

from tests.conftest import NOW
from tests.test_paper_cli import BUY, MIN, candle, main, sm  # noqa: F401 - `sm` is a fixture
from tests.test_paper_portfolio_api import AUTH, client
from tradeplat.db import make_sessionmaker
from tradeplat.market_data.models import Candle, Exchange, Timeframe
from tradeplat.market_data.repository import candle_to_row
from tradeplat.paper.journal_sql import SqlJournal

DAY = timedelta(days=1)


def store(maker, symbol, tf, opened, close):
    c = D(close)
    with maker() as s, s.begin():
        s.add(candle_to_row(Candle(exchange=Exchange.BINANCE, symbol=symbol, timeframe=Timeframe(tf),
                                   open_time_ms=int(opened.timestamp() * 1000), open=c, high=c, low=c, close=c,
                                   volume=D(1), source="test", fetched_at=NOW)))


def test_drawdown_history(sm, migrated_db):  # noqa: F811
    assert main(BUY, now=NOW) == 0  # deposit of 10,000 at NOW, which is on an hour
    candle(sm, 0)
    assert main(["update"], now=NOW + 2 * MIN) == 0  # 0.019 at 100050, fee 1.90095: cash 8097.14905
    for hour, close in ((0, "100000"), (1, "110000"), (2, "90000"), (4, "100000")):  # hour 3 is missing
        store(sm, "BTCUSDT", "1h", NOW + timedelta(hours=hour), close)
    before = SqlJournal.load(sm).head_hash
    with client(migrated_db) as c:
        assert c.get("/paper/drawdown").status_code == 401
        assert c.get("/paper/drawdown?timeframe=1m", headers=AUTH).status_code == 422
        out = c.get("/paper/drawdown?timeframe=1h", headers=AUTH).json()
    assert SqlJournal.load(sm).head_hash == before
    points = out["points"]
    assert [p["equity"] and D(p["equity"]) for p in points] == [
        D("10000"), D("9997.14905"), D("10187.14905"), D("9807.14905"), None, D("9997.14905")]
    assert points[4]["missing_prices"] == ["BTCUSDT"] and points[4]["drawdown_pct"] is None
    # 2.85095 below 10000; then 380 and 190 below the new peak of 10187.14905
    assert [points[i]["drawdown_pct"] for i in (0, 1, 2)] == ["0", "0.028509", "0"]
    assert abs(D(points[3]["drawdown_pct"]) - D("3.730189")) <= D("0.000001")
    assert abs(D(points[5]["drawdown_pct"]) - D("1.865094")) <= D("0.000001")
    assert out["max_drawdown_pct"] == points[3]["drawdown_pct"] and out["unknown_points"] == 1
    assert D(out["peak_equity"]) == D("10187.14905")


@pytest.mark.parametrize("days,sign,expected,reason", [
    (31, 1, 1.0, None), (31, -1, -1.0, None), (20, 1, None, "not_enough_data"), (31, 0, None, "no_price_change")])
def test_correlation(migrated_db, days, sign, expected, reason):
    maker = make_sessionmaker(migrated_db)
    a, b = D(100), D(100)
    for n in range(days):  # b's daily return is a's, its opposite, or nothing
        store(maker, "BTCUSDT", "1d", NOW + n * DAY, a.quantize(D("0.00000001")))
        store(maker, "ETHUSDT", "1d", NOW + n * DAY, b.quantize(D("0.00000001")))
        r = D("0.01") if n % 3 else D("-0.02")
        a, b = a * (1 + r), b * (1 + sign * r)
    with client(migrated_db) as c:
        assert c.get("/paper/correlation").status_code == 401
        (pair,) = c.get("/paper/correlation", headers=AUTH).json()["pairs"]
    assert pair["symbols"] == ["BTCUSDT", "ETHUSDT"] and pair["shared_days"] == days - 1
    assert pair["correlation"] == expected and pair["reason"] == reason
