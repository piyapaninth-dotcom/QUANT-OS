import ast
import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from pathlib import Path

import pytest

from tradeplat.market_data import metadata_policy as mp
from tradeplat.market_data.metadata_policy import Outcome as O
from tradeplat.market_data.models import Exchange, SymbolInfo, Ticker

T0 = datetime(2026, 12, 1, tzinfo=UTC)


def sym(**kw: object) -> SymbolInfo:
    base: dict[str, object] = dict(
        exchange=Exchange.BINANCE, symbol="BTCUSDT", base_asset="BTC", quote_asset="USDT", is_trading=True,
        tick_size=D("0.01"), step_size=D("0.00001"), min_qty=D("0.00001"), max_qty=D("9000"),
        min_notional=D("5"), source="binance:spot:rest", fetched_at=T0)
    return SymbolInfo(**{**base, **kw})


def tick(**kw: object) -> Ticker:
    base: dict[str, object] = dict(
        exchange=Exchange.BINANCE, symbol="BTCUSDT", last_price=D("100"), bid=D("99.5"), ask=D("100.5"),
        volume_24h=D("10"), quote_volume_24h=D("1000"), price_change_pct_24h=D("1.5"), exchange_time_ms=1000,
        source="binance:spot:rest", fetched_at=T0)
    return Ticker(**{**base, **kw})


def test_symbol_new_and_identical_even_with_different_provenance():
    assert mp.classify_symbol(sym(), None).outcome is O.NEW
    later = sym(fetched_at=T0 + timedelta(hours=1), tick_size=D("0.0100"))  # 0.0100 == 0.01 numerically
    assert mp.classify_symbol(later, sym()).outcome is O.UNCHANGED


@pytest.mark.parametrize("field,value", [
    ("tick_size", D("0.1")), ("step_size", D("0.001")), ("min_qty", D("0.001")), ("max_qty", D("100")),
    ("min_notional", D("10")), ("is_trading", False)])
def test_symbol_each_rule_change_is_reported_with_old_and_new(field, value):
    d = mp.classify_symbol(sym(fetched_at=T0 + timedelta(seconds=1), **{field: value}), sym())
    assert d.outcome is O.CHANGED
    assert list(d.changes) == [field] and d.changes[field] == (getattr(sym(), field), value)


def test_symbol_older_and_same_instant_changes_are_not_applied():
    assert mp.classify_symbol(sym(fetched_at=T0 - timedelta(seconds=1), tick_size=D("0.1")), sym()).outcome is O.STALE
    assert mp.classify_symbol(sym(tick_size=D("0.1")), sym()).outcome is O.AMBIGUOUS


def test_symbol_identity_and_invalid_constraints():
    d = mp.classify_symbol(sym(quote_asset="BUSD", fetched_at=T0 + timedelta(1)), sym())
    assert d.reason == "base_quote_changed"
    assert mp.classify_symbol(sym(symbol="ETHUSDT"), sym()).reason == "identity_mismatch"
    assert mp.classify_symbol(sym(exchange=Exchange.BYBIT), sym()).reason == "identity_mismatch"
    for bad in (dict(tick_size=D("0")), dict(step_size=D("-1")), dict(min_notional=D("-1")),
                dict(min_qty=D("10"), max_qty=D("1"))):
        assert mp.classify_symbol(sym(**bad), None).outcome is O.INVALID


def test_symbol_exact_decimal_extremes():
    tiny, huge = D("0.000000000000000001"), D("99999999999999999999.999999999999999999")
    a = sym(tick_size=tiny, step_size=tiny, min_qty=tiny, max_qty=huge)
    b = sym(tick_size=tiny, step_size=tiny, min_qty=tiny, max_qty=huge - tiny, fetched_at=T0 + timedelta(1))
    d = mp.classify_symbol(b, a)
    assert d.outcome is O.CHANGED and list(d.changes) == ["max_qty"]


def test_audit_payload_is_json_safe_canonical_and_only_for_changes():
    old, new = sym(), sym(tick_size=D("0.00000001"), fetched_at=T0 + timedelta(1))
    d = mp.classify_symbol(new, old)
    p = mp.symbol_audit_payload(new, old, d)
    assert p["old"] == {"tick_size": "0.01"} and p["new"] == {"tick_size": "0.00000001"}  # never "1E-8"
    assert p["exchange"] == "binance" and p["changed_fields"] == ["tick_size"]
    assert json.loads(json.dumps(p)) == p
    with pytest.raises(ValueError):
        mp.symbol_audit_payload(old, old, mp.classify_symbol(old, old))
    assert not {"url", "sql", "password", "token"} & set(json.dumps(p).lower().replace('"', " ").split())


def test_ticker_new_identical_and_newer_window():
    assert mp.classify_ticker(tick(), None).outcome is O.NEW
    assert mp.classify_ticker(tick(fetched_at=T0 + timedelta(1)), tick()).outcome is O.UNCHANGED
    d = mp.classify_ticker(tick(exchange_time_ms=2000, last_price=D("101")), tick())
    assert d.outcome is O.CHANGED and set(d.changes) == {"last_price", "exchange_time_ms"}


def test_ticker_older_window_is_stale_even_with_newer_fetched_at():
    d = mp.classify_ticker(tick(exchange_time_ms=500, fetched_at=T0 + timedelta(1), last_price=D("1")), tick())
    assert d.outcome is O.STALE


def test_ticker_equal_window_with_different_content_is_ambiguous():
    assert mp.classify_ticker(tick(last_price=D("101")), tick()).outcome is O.AMBIGUOUS


@pytest.mark.parametrize("bad", [
    dict(last_price=D("0")), dict(last_price=D("-1")), dict(bid=D("101"), ask=D("100")), dict(bid=D("0")),
    dict(bid=None), dict(exchange_time_ms=None), dict(exchange_time_ms=0), dict(volume_24h=D("-1"))])
def test_ticker_invalid(bad):
    assert mp.classify_ticker(tick(**bad), None).outcome is O.INVALID


def test_ticker_locked_quote_and_missing_quote_are_allowed_and_stored_without_time_is_replaced():
    assert mp.classify_ticker(tick(bid=D("100"), ask=D("100")), None).outcome is O.NEW
    assert mp.classify_ticker(tick(bid=None, ask=None), None).outcome is O.NEW
    assert mp.classify_ticker(tick(), tick(exchange_time_ms=None)).outcome is O.CHANGED


def test_ticker_identity_mismatch_and_decimal_extremes():
    assert mp.classify_ticker(tick(symbol="ETHUSDT"), tick()).reason == "identity_mismatch"
    big = D("99999999999999999999.999999999999999999")
    d = mp.classify_ticker(tick(last_price=big, bid=None, ask=None, exchange_time_ms=2000),
                           tick(last_price=big - D("1E-18")))
    assert d.outcome is O.CHANGED


def test_deterministic_and_immutable():
    a, b = mp.classify_symbol(sym(tick_size=D("0.1"), fetched_at=T0 + timedelta(1)), sym()), \
        mp.classify_symbol(sym(tick_size=D("0.1"), fetched_at=T0 + timedelta(1)), sym())
    assert a == b
    with pytest.raises(TypeError):
        a.changes["x"] = (1, 2)  # type: ignore[index]
    with pytest.raises(AttributeError):
        a.outcome = O.NEW  # type: ignore[misc]


def test_module_has_no_io_network_database_or_trading_imports():
    tree = ast.parse(Path(mp.__file__).read_text(encoding="utf-8"))
    mods = {n.module or "" for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)} | {
        a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    banned = ("sqlalchemy", "httpx", "socket", "requests", "tradeplat.db", "tradeplat.trading", "tradeplat.execution",
              "os", "time", "subprocess", "tradeplat.market_data.providers", "tradeplat.market_data.lease")
    assert not [m for m in mods if m in banned or m.startswith(tuple(b + "." for b in banned))]
