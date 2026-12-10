# ruff: noqa: F401, F811
"""Symbol-rule and ticker writers (M2-C5b). The write rules run on SQLite; fencing is proved on PostgreSQL (CI only)."""
import ast
import threading
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from tests.test_lease import engine, expire, quick, sqlite_engine, stand_in, take
from tests.test_metadata_policy import T0, sym, tick
from tradeplat.db import AuditLog, MarketSymbolRow, TickerRow
from tradeplat.market_data import lease as lease_mod
from tradeplat.market_data.lease import (
    MAX_METADATA_BATCH,
    LeaseLost,
    MetadataRefused,
    MetadataResult,
    _apply_symbols,
    _apply_tickers,
    store_symbols_fenced,
    store_tickers_fenced,
)

LATER = timedelta(hours=1)


def run(engine_, fn, items):
    with Session(engine_) as s, s.begin():
        return fn(s, items)


def table(engine_, model):
    with Session(engine_) as s:
        return list(s.scalars(select(model)))


def audits(engine_):
    with Session(engine_) as s:
        return list(s.scalars(select(AuditLog).where(AuditLog.action == "market_symbol_rules_changed")))


# --- write rules (SQLite) ---

def test_new_then_identical_batch_is_idempotent(sqlite_engine):
    batch = [sym(), sym(symbol="ETHUSDT", base_asset="ETH")]
    assert run(sqlite_engine, _apply_symbols, batch) == MetadataResult(2, 0, 0, 0)
    assert run(sqlite_engine, _apply_symbols, batch) == MetadataResult(0, 0, 2, 0)  # a restart changes nothing
    assert len(table(sqlite_engine, MarketSymbolRow)) == 2 and audits(sqlite_engine) == []


def test_exact_decimals_round_trip(sqlite_engine):
    tiny, huge = D("0.000000000000000001"), D("99999999999999999999.999999999999999999")
    run(sqlite_engine, _apply_symbols, [sym(tick_size=tiny, max_qty=huge)])
    row = table(sqlite_engine, MarketSymbolRow)[0]
    assert (row.tick_size, row.max_qty) == (tiny, huge)


def test_changed_rule_updates_and_audits_old_and_new_together(sqlite_engine):
    run(sqlite_engine, _apply_symbols, [sym()])
    r = run(sqlite_engine, _apply_symbols, [sym(tick_size=D("0.1"), is_trading=False, fetched_at=T0 + LATER)])
    assert r == MetadataResult(0, 1, 0, 0)
    row = table(sqlite_engine, MarketSymbolRow)[0]
    assert row.tick_size == D("0.1") and row.is_trading is False
    (a,) = audits(sqlite_engine)
    assert a.actor == "market_data"
    assert a.detail["old"] == {"is_trading": True, "tick_size": "0.01"}
    assert a.detail["new"] == {"is_trading": False, "tick_size": "0.1"}


def test_stale_is_skipped_and_counted_not_stored(sqlite_engine):
    run(sqlite_engine, _apply_symbols, [sym()])
    r = run(sqlite_engine, _apply_symbols, [sym(tick_size=D("0.1"), fetched_at=T0 - LATER)])
    assert r == MetadataResult(0, 0, 0, 1)
    assert table(sqlite_engine, MarketSymbolRow)[0].tick_size == D("0.01")


def test_ambiguous_or_invalid_row_refuses_whole_batch_and_writes_nothing(sqlite_engine):
    run(sqlite_engine, _apply_symbols, [sym()])
    for bad in (sym(tick_size=D("0.1")), sym(tick_size=D("0"))):  # same instant (ambiguous) / unusable
        with pytest.raises(MetadataRefused), Session(sqlite_engine) as s, s.begin():
            _apply_symbols(s, [sym(symbol="ETHUSDT", base_asset="ETH"), bad])
    assert [r.symbol for r in table(sqlite_engine, MarketSymbolRow)] == ["BTCUSDT"]


def test_batch_shape_is_refused(sqlite_engine):
    from tradeplat.market_data.models import Exchange
    for items in ([], [sym(), sym()], [sym(), sym(symbol="ETHUSDT", exchange=Exchange.BYBIT)],
                  [sym(symbol=f"A{i:02}") for i in range(MAX_METADATA_BATCH + 1)]):
        with pytest.raises(MetadataRefused), Session(sqlite_engine) as s, s.begin():
            _apply_symbols(s, items)
    assert table(sqlite_engine, MarketSymbolRow) == []


def test_audit_failure_rolls_back_the_rule_update(sqlite_engine, monkeypatch):
    run(sqlite_engine, _apply_symbols, [sym()])
    monkeypatch.setattr(lease_mod, "audit", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("audit down")))
    with pytest.raises(RuntimeError), Session(sqlite_engine) as s, s.begin():
        _apply_symbols(s, [sym(tick_size=D("0.1"), fetched_at=T0 + LATER)])
    assert table(sqlite_engine, MarketSymbolRow)[0].tick_size == D("0.01")


def test_tickers_new_identical_changed_stale_and_exact(sqlite_engine):
    big = D("99999999999999999999.999999999999999999")
    assert run(sqlite_engine, _apply_tickers, [tick(last_price=big)]) == MetadataResult(1, 0, 0, 0)
    same = [tick(last_price=big, fetched_at=T0 + LATER)]
    assert run(sqlite_engine, _apply_tickers, same) == MetadataResult(0, 0, 1, 0)
    assert run(sqlite_engine, _apply_tickers, [tick(exchange_time_ms=2000)]) == MetadataResult(0, 1, 0, 0)
    old = [tick(exchange_time_ms=1500, fetched_at=T0 + LATER)]
    assert run(sqlite_engine, _apply_tickers, old) == MetadataResult(0, 0, 0, 1)
    row = table(sqlite_engine, TickerRow)
    assert len(row) == 1 and row[0].last_price == D("100") and row[0].exchange_time_ms == 2000  # latest only


def test_ticker_ambiguous_or_crossed_refuses_whole_batch(sqlite_engine):
    run(sqlite_engine, _apply_tickers, [tick()])
    for bad in (tick(last_price=D("101")), tick(bid=D("101"), ask=D("100"), symbol="ETHUSDT")):
        with pytest.raises(MetadataRefused), Session(sqlite_engine) as s, s.begin():
            _apply_tickers(s, [tick(symbol="XRPUSDT", exchange_time_ms=9), bad])
    assert [r.symbol for r in table(sqlite_engine, TickerRow)] == ["BTCUSDT"]


# --- the fenced wrappers (wiring on SQLite, real fencing on PostgreSQL) ---

def test_wiring_fenced_writers_commit_once(stand_in):
    lease = lease_mod.Lease(lease_mod.MARKET_SYNC, "h", 1, datetime.now(UTC) + timedelta(minutes=5))
    with Session(stand_in) as s, s.begin():
        row = s.get(lease_mod.WorkerLeaseRow, lease.name)  # the row migration 0003 inserted
        now = datetime.now(UTC).replace(tzinfo=None)
        row.holder_id, row.fencing_token, row.acquired_at, row.heartbeat_at = "h", 1, now, now
        row.expires_at = now + timedelta(minutes=5)
    assert store_symbols_fenced(stand_in, lease, [sym()]).inserted == 1
    assert store_tickers_fenced(stand_in, lease, [tick()]).inserted == 1


def test_pg_writers_store_and_stay_idempotent(engine):
    lease = take(engine)
    assert store_symbols_fenced(engine, lease, [sym()]) == MetadataResult(1, 0, 0, 0)
    assert store_symbols_fenced(engine, lease, [sym()]) == MetadataResult(0, 0, 1, 0)
    assert store_tickers_fenced(engine, lease, [tick()]).inserted == 1
    r = store_symbols_fenced(engine, lease, [sym(min_notional=D("10"), fetched_at=T0 + LATER)])
    assert r.updated == 1 and len(audits(engine)) == 1


def test_pg_lost_lease_writes_nothing(engine):
    lease = take(engine)
    expire(engine)
    with pytest.raises(LeaseLost):
        store_symbols_fenced(engine, lease, [sym()])
    with pytest.raises(LeaseLost):
        store_tickers_fenced(engine, lease, [tick()])
    assert table(engine, MarketSymbolRow) == [] and table(engine, TickerRow) == []


def test_pg_takeover_fences_the_old_holder(engine):
    old = take(engine, "holder-a")
    expire(engine)
    take(engine, "holder-b")
    with pytest.raises(LeaseLost):
        store_symbols_fenced(engine, old, [sym()])
    assert table(engine, MarketSymbolRow) == []


def test_pg_two_writers_one_lease_never_both_write(engine, quick):
    lease = take(engine)
    errors, results = [], []

    def go(sym_name):
        try:
            results.append(store_symbols_fenced(engine, lease, [sym(symbol=sym_name)]))
        except Exception as e:  # noqa: BLE001
            errors.append(e)

    threads = [threading.Thread(target=go, args=(n,)) for n in ("AAAUSDT", "BBBUSDT")]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert not errors and len(table(engine, MarketSymbolRow)) == 2  # same holder: serialised by the row lock, both fine


def test_no_network_or_trading_imports_in_the_new_code():
    src = Path(lease_mod.__file__).read_text(encoding="utf-8")
    mods = {n.module or "" for n in ast.walk(ast.parse(src)) if isinstance(n, ast.ImportFrom)}
    assert not [m for m in mods if m.startswith(("httpx", "tradeplat.trading", "tradeplat.market_data.providers"))]
