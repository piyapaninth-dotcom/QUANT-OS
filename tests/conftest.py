import argparse
import os
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D

import pytest
from alembic import command
from sqlalchemy import create_engine, inspect, text

os.environ["APP_ENV"] = "test"
# environment beats .env: a developer who switched the paid AI on must never pay for a test run
os.environ["AI_PROVIDER"] = "fake"
os.environ["ANTHROPIC_API_KEY"] = ""
os.environ["PGTZ"] = "UTC"  # some tests read raw timestamps and expect UTC, as on the CI server

from tests.pg_guard import UnsafeTestDatabase, validate_test_postgres_url  # noqa: E402
from tradeplat.core.config import ROOT, load_risk_config  # noqa: E402
from tradeplat.core.schemas import MarketSnapshot, PortfolioSnapshot, SymbolRules  # noqa: E402
from tradeplat.db import alembic_config  # noqa: E402

NOW = datetime(2026, 12, 6, 12, 0, tzinfo=UTC)


def migrate(url: str) -> str:
    """Bring a test database to the latest schema, exactly like `alembic upgrade head` does."""
    command.upgrade(alembic_config(url), "head")
    return url


# The two provider_state rows added by migration 0007. Tests may leave them restricted; the downgrade must still run.
NEW_PROVIDER_ROWS = ("coingecko_rest_metadata", "binance_ws_notify")
CLEAR_NEW_PROVIDER_ROWS = (
    "UPDATE provider_state SET manual_block = false, ban_until = NULL, cooldown_until = NULL, strikes = 0, "
    "last_restriction_kind = NULL, last_http_status = NULL, last_restriction_at = NULL, requested_wait_s = NULL, "
    "in_flight_holder = NULL, in_flight_epoch = 0, in_flight_until = NULL "
    "WHERE provider IN ('coingecko_rest_metadata', 'binance_ws_notify')")


def wipe(url: str) -> None:
    """Downgrade a THROWAWAY database to empty. The URL is re-validated here (fail closed, before anything is touched).
    Migrations 0006, 0007 and 0008 refuse to erase history or restrictions unless told to; the confirmations are
    given here only, and only the two rows added by 0007 are reset (binance_spot is never touched; the migration
    guard stays)."""
    validate_test_postgres_url(url, os.environ)
    engine = create_engine(url)
    try:
        with engine.begin() as c:  # one short transaction; an error propagates and rolls back
            if inspect(c).has_table("provider_state"):
                c.execute(text(CLEAR_NEW_PROVIDER_ROWS))
    finally:
        engine.dispose()
    cfg = alembic_config(url)
    cfg.cmd_opts = argparse.Namespace(x=["confirm_erase_signal_history=yes", "confirm_erase_network_authorization=yes",
                                        "confirm_erase_paper_journal=yes"])
    command.downgrade(cfg, "base")


def test_postgres_url() -> str:
    """The validated disposable PostgreSQL URL; skips locally when unset, FAILS when unset in CI or when unsafe.
    Runs before any downgrade (which drops every table), so a wrong target is refused, never wiped."""
    url = os.environ.get("TEST_POSTGRES_URL")
    if not url:
        if os.environ.get("CI"):  # GitHub Actions sets CI=true: Postgres coverage must not silently vanish there
            pytest.fail("TEST_POSTGRES_URL must be set in CI")
        pytest.skip("TEST_POSTGRES_URL not set (CI runs these against PostgreSQL 16)")
    try:
        return validate_test_postgres_url(url, os.environ)
    except UnsafeTestDatabase as e:
        pytest.fail(f"refusing to use TEST_POSTGRES_URL: {e}")


@pytest.fixture(params=["sqlite", "postgres"])
def empty_db(request, tmp_path):
    """URL of an EMPTY database, on SQLite and (when TEST_POSTGRES_URL is set) PostgreSQL. Tests migrate it."""
    if request.param == "sqlite":
        yield f"sqlite:///{tmp_path / 'm.db'}"
        return
    url = test_postgres_url()
    wipe(url)  # start empty; the CI database is throwaway
    yield url
    wipe(url)


@pytest.fixture
def migrated_db(empty_db):
    """The same, migrated to the latest revision."""
    return migrate(empty_db)


@pytest.fixture
def postgres_db():
    """A migrated, empty PostgreSQL 16 database for behaviour SQLite cannot show. Skipped locally without
    TEST_POSTGRES_URL; fails (never skips) in CI, where the service always exists."""
    url = test_postgres_url()
    wipe(url)
    yield migrate(url)
    wipe(url)


@pytest.fixture
def db_url(tmp_path):
    return migrate(f"sqlite:///{tmp_path / 't.db'}")


@pytest.fixture
def cfg():
    return load_risk_config(ROOT / "config" / "risk.toml")


def ev():
    return {"claim": "4H higher low above 1D EMA50", "source_id": "candles:BTCUSDT:4h", "observed_at": NOW}


def proposal_dict(**over):
    # Equity 10_000, risk 0.5% = 50 USDT. Entry 100000, stop 99000 (1% away). Spot taker fee 0.1%, slippage 5 bps.
    # per-unit loss = 1000 move + 100 buy fee + 99 sell fee + 50 slippage = 1249 -> max qty floor(50/1249) = 0.040
    d = dict(
        trade_id="t-00000001", symbol="BTCUSDT", market_type="SPOT", direction="LONG",
        strategy_id="swing_trend", strategy_version="0.1.0", timeframe="4h", market_regime="WEAK_UPTREND",
        proposed_entry="100000", proposed_stop_loss="99000", proposed_take_profit="103000",
        proposed_position_size="0.010", estimated_risk="12.49", estimated_fees="2",
        expected_reward_to_risk="3", confidence_score=0.6,
        supporting_evidence=[ev()], contradictory_evidence=[], news_context="none material",
        technical_context="uptrend", volume_context="normal",
        invalidation_conditions=["4H close below 99000"],
        data_timestamps={"price": NOW - timedelta(seconds=5), "orderbook": NOW - timedelta(seconds=10)},
        agent_reports=["r1"],
    )
    d.update(over)
    return d


@pytest.fixture
def portfolio():
    return PortfolioSnapshot(equity=D(10_000), available_cash=D(10_000), peak_equity=D(10_000),
                             realized_pnl_today=D(0), realized_pnl_week=D(0))


@pytest.fixture
def market():
    return MarketSnapshot(
        symbol="BTCUSDT", bid=D("99999.9"), ask=D("100000.0"), quote_volume_24h=D("10000000000"),
        rules=SymbolRules(tick_size=D("0.1"), step_size=D("0.001"), min_qty=D("0.001"), max_qty=D("1000"),
                          min_notional=D("100")),
    )


def _local_hosts() -> set[str]:
    return {"localhost", "127.0.0.1", "::1"}  # a TEST_POSTGRES_URL host never widens this (tests/pg_guard.py)


@pytest.fixture(autouse=True)
def _no_external_network(monkeypatch):
    """Tests never reach the internet: name lookups and connections to anything but loopback raise.
    HTTP behaviour is tested with httpx.MockTransport, which needs no socket at all."""
    import socket
    allowed = _local_hosts()
    real_getaddrinfo, real_connect = socket.getaddrinfo, socket.socket.connect

    def is_allowed(host) -> bool:
        name = host.decode() if isinstance(host, bytes) else host
        return name is None or name == "" or name in allowed or str(name).startswith("127.")

    def guarded_getaddrinfo(host, *args, **kwargs):
        if not is_allowed(host):
            raise RuntimeError(f"tests must not use the network (name lookup for {host!r})")
        return real_getaddrinfo(host, *args, **kwargs)

    def guarded_connect(self, address):
        if isinstance(address, tuple) and address and not is_allowed(address[0]):
            raise RuntimeError(f"tests must not use the network (connect to {address[0]!r})")
        return real_connect(self, address)

    monkeypatch.setattr(socket, "getaddrinfo", guarded_getaddrinfo)
    monkeypatch.setattr(socket.socket, "connect", guarded_connect)
