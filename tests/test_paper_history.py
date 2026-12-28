"""Drawdown history and correlation (D-047). Expected numbers are worked out by hand."""
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D

import pytest

from tests.conftest import NOW
from tests.test_paper_cli import BUY, MIN, candle, main, sm  # noqa: F401 - `sm` is a fixture
from tests.test_paper_portfolio_api import AUTH, client
from tradeplat.db import CandleRow, PaperJournalHeadRow, make_sessionmaker
from tradeplat.market_data.models import Candle, Exchange, Timeframe
from tradeplat.market_data.repository import candle_to_row
from tradeplat.paper import history
from tradeplat.paper.journal_sql import SqlJournal

DAY = timedelta(days=1)
START = NOW - 40 * DAY  # the daily candles must already be closed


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
        store(maker, "BTCUSDT", "1d", START + n * DAY, a.quantize(D("0.00000001")))
        store(maker, "ETHUSDT", "1d", START + n * DAY, b.quantize(D("0.00000001")))
        r = D("0.01") if n % 3 else D("-0.02")
        a, b = a * (1 + r), b * (1 + sign * r)
    with client(migrated_db) as c:
        assert c.get("/paper/correlation").status_code == 401
        (pair,) = c.get("/paper/correlation", headers=AUTH).json()["pairs"]
    assert pair["symbols"] == ["BTCUSDT", "ETHUSDT"] and pair["shared_days"] == days - 1
    assert pair["correlation"] == expected and pair["reason"] == reason


def test_drawdown_unknown_is_not_zero_and_a_correction_changes_the_fingerprint(sm, migrated_db):  # noqa: F811
    assert main(BUY, now=NOW) == 0
    candle(sm, 0)
    assert main(["update"], now=NOW + 2 * MIN) == 0
    with client(migrated_db) as c:
        def get():
            return c.get("/paper/drawdown?timeframe=1h", headers=AUTH).json()

        empty = get()  # no hourly candle at all
        assert empty["points"] == [] and empty["max_drawdown_pct"] is None and empty["peak_equity"] is None
        store(sm, "BTCUSDT", "1h", NOW, "100000")
        store(sm, "BTCUSDT", "1h", NOW + timedelta(hours=1), "110000")
        first = get()
        assert first["max_drawdown_is_lower_bound"] is False
        with sm() as s, s.begin():
            row = s.query(CandleRow).filter_by(timeframe="1h", open_time_ms=int(NOW.timestamp() * 1000)).one()
            s.delete(row)
        store(sm, "BTCUSDT", "1h", NOW, "90000")
        second = get()
    assert first["provenance"]["candles_sha256"] != second["provenance"]["candles_sha256"]
    assert first["provenance"]["journal_seq"] == second["provenance"]["journal_seq"]


def test_drawdown_refuses_a_journal_that_changed_during_the_read(sm, migrated_db, monkeypatch):  # noqa: F811
    assert main(BUY, now=NOW) == 0
    candle(sm, 0)
    real = history._closes

    def trade_meanwhile(*args):
        assert main(["update"], now=NOW + 2 * MIN) == 0
        return real(*args)

    monkeypatch.setattr(history, "_closes", trade_meanwhile)
    with client(migrated_db) as c:
        assert c.get("/paper/drawdown", headers=AUTH).status_code == 409


def test_correlation_ignores_a_day_that_has_not_closed(migrated_db):
    maker = make_sessionmaker(migrated_db)
    today = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    for n in (1, 0):
        store(maker, "BTCUSDT", "1d", today - n * DAY, "100")
    with client(migrated_db) as c:
        assert c.get("/paper/correlation", headers=AUTH).json()["newest_day"] == (today - DAY).date().isoformat()


def test_a_damaged_journal_is_409_for_drawdown(sm, migrated_db):  # noqa: F811
    assert main(BUY, now=NOW) == 0
    with sm() as s, s.begin():
        s.query(PaperJournalHeadRow).update({"head_hash": "0" * 64})
    with client(migrated_db) as c:
        assert c.get("/paper/drawdown", headers=AUTH).status_code == 409


def correct(maker, symbol, tf, opened, close):
    with maker() as s, s.begin():
        s.query(CandleRow).filter_by(symbol=symbol, timeframe=tf, open_time_ms=int(opened.timestamp() * 1000)).delete()
    store(maker, symbol, tf, opened, close)


@pytest.mark.parametrize("skip,shared,reason", [
    (None, 20, None),  # 21 days are exactly the 20 returns needed
    (10, 18, "not_enough_data")])  # a missing day loses its own return and the next one: nothing is filled in
def test_correlation_shared_days_and_gaps(migrated_db, skip, shared, reason):
    maker = make_sessionmaker(migrated_db)
    for n in range(21):
        store(maker, "BTCUSDT", "1d", START + n * DAY, str(100 + n % 3))
        if n != skip:
            store(maker, "ETHUSDT", "1d", START + n * DAY, str(100 + n % 3))
    with client(migrated_db) as c:
        def get():
            return c.get("/paper/correlation", headers=AUTH).json()

        first = get()
        correct(maker, "BTCUSDT", "1d", START + 5 * DAY, "150")
        second = get()
    (pair,) = first["pairs"]
    assert pair["shared_days"] == shared and pair["reason"] == reason
    assert first["candles_sha256"] != second["candles_sha256"]


def test_a_correction_during_the_read_does_not_mix_into_the_result(sm, migrated_db, monkeypatch):  # noqa: F811
    assert main(BUY, now=NOW) == 0
    candle(sm, 0)
    assert main(["update"], now=NOW + 2 * MIN) == 0
    store(sm, "BTCUSDT", "1h", NOW + timedelta(hours=1), "110000")
    real = history._closes

    def correct_meanwhile(*args):
        out = real(*args)
        correct(sm, "BTCUSDT", "1h", NOW + timedelta(hours=1), "90000")
        return out

    with client(migrated_db) as c:
        def get():
            out = c.get("/paper/drawdown?timeframe=1h", headers=AUTH).json()
            return out["points"], out["provenance"]["candles_sha256"]

        before = get()
        monkeypatch.setattr(history, "_closes", correct_meanwhile)
        during = get()
        monkeypatch.setattr(history, "_closes", real)
        after = get()
    assert during == before  # the old price with the old fingerprint
    assert after[0] != before[0] and after[1] != before[1]
