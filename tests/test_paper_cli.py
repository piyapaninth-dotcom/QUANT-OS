"""The pretend-trade command (D-045): buy, fill on a later candle, sell, and the refusals."""
from datetime import timedelta
from decimal import Decimal as D

import pytest

from tests.conftest import NOW
from tradeplat.db import MarketSymbolRow, SystemState, TickerRow, make_sessionmaker
from tradeplat.market_data.models import Candle, Exchange, Timeframe
from tradeplat.market_data.repository import candle_to_row
from tradeplat.paper.cli import main as cli
from tradeplat.paper.journal_sql import SqlJournal
from tradeplat.paper.readmodel import orders_view, reconciliation, trades_view

MIN = timedelta(minutes=1)
BUY = ["buy", "btcusdt", "--stop", "99000", "--target", "102000"]


def main(argv, *, now):
    return cli(argv, clock=lambda: int(now.timestamp() * 1000))


@pytest.fixture
def sm(migrated_db, monkeypatch):  # SQLite, and PostgreSQL where CI provides it
    monkeypatch.setenv("DATABASE_URL", migrated_db)
    maker = make_sessionmaker(migrated_db)
    with maker() as s, s.begin():
        s.add(MarketSymbolRow(exchange="binance", symbol="BTCUSDT", base_asset="BTC", quote_asset="USDT",
                              is_trading=True, tick_size=D("0.01"), step_size=D("0.00001"), min_qty=D("0.00001"),
                              max_qty=D("9000"), min_notional=D("5"), source="test", fetched_at=NOW))
        s.add(TickerRow(exchange="binance", symbol="BTCUSDT", last_price=D("100000"), bid=D("99999.99"),
                        ask=D("100000"), volume_24h=D("10000"), quote_volume_24h=D("1000000000"), source="test",
                        fetched_at=NOW))
    return maker


def candle(sm, minute, high="100100", low="99900", volume="100"):
    opened = NOW + minute * MIN
    with sm() as s, s.begin():
        s.add(candle_to_row(Candle(exchange=Exchange.BINANCE, symbol="BTCUSDT", timeframe=Timeframe("1m"),
                                   open_time_ms=int(opened.timestamp() * 1000), open=D("100000"), high=D(high),
                                   low=D(low), close=D("100000"), volume=D(volume), source="test", fetched_at=NOW)))


def state(sm):
    j = SqlJournal.load(sm)
    assert reconciliation(j, frozenset())["reconciled"]
    return {o["order_id"].rsplit(":", 1)[1]: o["status"] for o in orders_view(j, frozenset())}, trades_view(
        j, frozenset())


def test_buy_fills_later_and_the_target_closes_it(sm, capsys):
    assert main(BUY, now=NOW) == 0
    assert state(sm)[1] == []  # nothing fills until a later candle exists
    candle(sm, 0)
    assert main(["update"], now=NOW + 2 * MIN) == 0
    orders, trades = state(sm)
    assert orders["entry"] == "FILLED" and [t["side"] for t in trades] == ["BUY"]
    candle(sm, 1, high="102500")
    assert main(["update"], now=NOW + 3 * MIN) == 0
    assert main(["update"], now=NOW + 3 * MIN) == 0  # the same candles again change nothing
    orders, trades = state(sm)
    assert orders["tp"] == "FILLED" and orders["sl"] == "CANCELED" and len(trades) == 2
    assert D(trades[1]["price"]) == D("102000")
    assert main(["status"], now=NOW + 3 * MIN) == 0
    assert '"positions": []' in capsys.readouterr().out


def test_sell(sm):
    main(BUY, now=NOW)
    candle(sm, 0)
    assert main(["sell", "BTCUSDT"], now=NOW + 2 * MIN) == 0
    candle(sm, 2)
    assert main(["update"], now=NOW + 4 * MIN) == 0
    assert [t["side"] for t in state(sm)[1]] == ["BUY", "SELL"]


def test_old_price_is_rejected_by_the_risk_engine(sm, capsys):
    assert main(BUY, now=NOW + timedelta(minutes=5)) == 1
    assert "stale_data:price" in capsys.readouterr().out
    assert state(sm) == ({}, [])


def test_kill_switch_refuses_a_buy_and_cancels_a_waiting_one(sm):
    main(BUY, now=NOW)
    with sm() as s, s.begin():
        s.add(SystemState(id=1, kill_switch=True))
    assert main(BUY, now=NOW) == 1
    candle(sm, 0)
    assert main(["update"], now=NOW + 2 * MIN) == 0
    orders, trades = state(sm)
    assert orders == {"entry": "CANCELED", "sl": "CANCELED", "tp": "CANCELED"} and trades == []


def test_nothing_stored_and_no_account(sm, capsys):
    assert main(["status"], now=NOW) == 1
    assert main(["buy", "ETHUSDT", "--stop", "1", "--target", "2"], now=NOW) == 1
    assert "download" in capsys.readouterr().out
    assert SqlJournal.load(sm) is None


def test_kill_switch_keeps_the_stop_and_target_of_a_holding(sm):
    main(BUY, now=NOW)
    candle(sm, 0)
    main(["update"], now=NOW + 2 * MIN)
    with sm() as s, s.begin():
        s.add(SystemState(id=1, kill_switch=True))
    candle(sm, 2, low="98000")
    assert main(["update"], now=NOW + 4 * MIN) == 0
    orders, trades = state(sm)
    assert orders["sl"] == "FILLED" and [t["side"] for t in trades] == ["BUY", "SELL"]


def test_cancel_takes_only_a_waiting_buy(sm, capsys):
    main(BUY, now=NOW)
    assert main(["status"], now=NOW) == 0
    out = capsys.readouterr().out
    entry = next(line.split('"')[1].split(": ")[0] for line in out.splitlines() if ":entry: " in line)
    assert "MANUAL" in out
    assert main(["cancel", entry.replace(":entry", ":sl")], now=NOW) == 1
    assert main(["cancel", entry], now=NOW) == 0
    assert main(["cancel", entry], now=NOW) == 1  # a repeat changes nothing
    assert state(sm) == ({"entry": "CANCELED", "sl": "CANCELED", "tp": "CANCELED"}, [])


def test_buy_and_sell_need_trusted_time(sm, capsys):
    assert cli(BUY, clock=lambda: None) == 1
    assert "trusted exchange time" in capsys.readouterr().out
    assert SqlJournal.load(sm) is None
    main(BUY, now=NOW)
    candle(sm, 0)
    assert cli(["sell", "BTCUSDT"], clock=lambda: None) == 1
    assert state(sm)[1] == []  # refused before anything was processed
    assert cli(["update"], clock=lambda: None) == 0  # fills and protective exits do not need it
    assert [t["side"] for t in state(sm)[1]] == ["BUY"]


def test_cancelling_a_partly_filled_buy_keeps_its_exits(sm):
    main(BUY, now=NOW)
    candle(sm, 0, volume="0.05")
    main(["update"], now=NOW + 2 * MIN)
    entry = next(o["order_id"] for o in orders_view(SqlJournal.load(sm), frozenset())
                 if o["order_id"].endswith(":entry"))
    assert state(sm)[0]["entry"] == "PARTIALLY_FILLED"
    assert main(["cancel", entry], now=NOW + 2 * MIN) == 0
    orders, _ = state(sm)
    assert orders == {"entry": "CANCELED", "sl": "OPEN", "tp": "OPEN"}
