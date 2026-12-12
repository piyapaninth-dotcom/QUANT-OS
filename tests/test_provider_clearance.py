"""Manual clearance of a provider block (D-020 S7). Part 1 is offline (SQLite or fakes, no network); part 2 needs real
PostgreSQL and is skipped locally without TEST_POSTGRES_URL (it runs in CI)."""
import socket
from contextlib import contextmanager
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, text

from scripts import clear_provider_block as cli
from tradeplat.core.config import ROOT
from tradeplat.market_data import provider_clearance as pc
from tradeplat.market_data.provider_clearance import (
    ClearanceOutcomeUnknown,
    ClearanceRefused,
    clear_manual_block_audited,
)
from tradeplat.market_data.provider_gate import CommitUnknown
from tradeplat.market_data.providers.base import ProviderGateUnavailable

OK = dict(provider="binance_spot", operator="alice", reason="legal review finished", confirm="CLEAR binance_spot")
FAKE_PG = SimpleNamespace(dialect=SimpleNamespace(name="postgresql"))


def call(engine, **over):
    return clear_manual_block_audited(engine, **{**OK, **over})


@pytest.fixture
def sqlite_engine():
    e = create_engine("sqlite://")
    yield e
    e.dispose()


# ---------------- part 1: offline ----------------

@pytest.mark.parametrize("over", [
    {"confirm": ""}, {"confirm": "clear binance_spot"}, {"confirm": "CLEAR binance_spot "}, {"confirm": "yes"},
    {"reason": ""}, {"reason": "   "}, {"reason": "x" * 501}, {"reason": "line\nbreak"},
    {"operator": ""}, {"operator": "  "}, {"operator": "a" * 65},
    {"provider": "binance_futures"}, {"provider": "Binance_Spot"}, {"provider": " binance_spot"}, {"provider": ""},
])
def test_invalid_requests_are_refused_before_the_database_is_touched(over, sqlite_engine):
    with pytest.raises(ClearanceRefused):
        call(sqlite_engine, **over)
    with sqlite_engine.connect() as c:  # nothing was created or touched
        assert c.execute(text("SELECT count(*) FROM sqlite_master")).scalar_one() == 0


def test_sqlite_is_refused_even_with_valid_input(sqlite_engine):
    with pytest.raises(ClearanceRefused, match="PostgreSQL"):
        call(sqlite_engine)


def test_an_unknown_commit_outcome_is_reported_and_never_retried(monkeypatch):
    calls = []

    @contextmanager
    def fake_txn(engine):
        calls.append(1)
        raise CommitUnknown("lost")
        yield  # pragma: no cover

    monkeypatch.setattr(pc, "_short_txn", fake_txn)
    with pytest.raises(ClearanceOutcomeUnknown, match="not retried"):
        call(FAKE_PG)
    assert calls == [1]


def test_other_database_failures_fail_closed_without_leaking_values(monkeypatch):
    @contextmanager
    def fake_txn(engine):
        raise ValueError("secret_value")
        yield  # pragma: no cover

    monkeypatch.setattr(pc, "_short_txn", fake_txn)
    with pytest.raises(ProviderGateUnavailable) as e:
        call(FAKE_PG)
    assert "secret" not in str(e.value) and "ValueError" in str(e.value)


def test_the_cli_refuses_sqlite_and_makes_no_network_connection(monkeypatch, tmp_path, capsys):
    def no_network(*a, **k):
        raise AssertionError("network used")

    monkeypatch.setattr(socket.socket, "connect", no_network)
    monkeypatch.setattr(socket, "getaddrinfo", no_network)
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'x.db'}")
    args = ["--provider", "binance_spot", "--operator", "alice", "--reason", "why", "--confirm", "CLEAR binance_spot"]
    assert cli.main(args) == 2
    assert "PostgreSQL" in capsys.readouterr().err
    assert cli.main(args[:-1] + ["nope"]) == 2


@pytest.mark.parametrize("flag", ["provider", "operator", "reason", "confirm"])
def test_every_cli_argument_is_required_and_there_is_no_force_option(flag):
    args = {"provider": "binance_spot", "operator": "a", "reason": "r", "confirm": "CLEAR binance_spot"}
    argv = [x for k, v in args.items() if k != flag for x in (f"--{k}", v)]
    with pytest.raises(SystemExit):
        cli.main(argv)
    assert "--force" not in (ROOT / "scripts" / "clear_provider_block.py").read_text(encoding="utf-8")


def test_a_bad_database_url_fails_cleanly_and_never_prints_it(monkeypatch, capsys):
    monkeypatch.setenv("DATABASE_URL", "not a url pw_secret123")
    args = ["--provider", "binance_spot", "--operator", "alice", "--reason", "why", "--confirm", "CLEAR binance_spot"]
    assert cli.main(args) == 4
    err = capsys.readouterr().err
    assert "pw_secret123" not in err and "Traceback" not in err


def test_audit_rows_are_only_ever_inserted_by_the_clearance_module():
    users = {p.name for p in (ROOT / "tradeplat").rglob("*.py") if "ProviderStateAuditRow" in p.read_text("utf-8")}
    assert users == {"db.py", "provider_clearance.py"}
    src = (ROOT / "tradeplat/market_data/provider_clearance.py").read_text(encoding="utf-8")
    assert src.count("s.add(") == 1 and "delete(" not in src and "update(" not in src.lower().replace("_update", "")
    assert not any(ROOT.joinpath("scripts").glob("*.py")) or all(
        "provider_state_audit" not in p.read_text("utf-8") for p in (ROOT / "scripts").glob("*.py"))


def test_only_the_clearance_module_imports_the_private_gate_helpers():
    helpers = ("_short_txn", "_load", "_store", "_db_now")
    for p in (ROOT / "tradeplat").rglob("*.py"):
        text_ = p.read_text(encoding="utf-8")
        if p.name not in ("provider_gate.py", "provider_clearance.py", "lease.py") and "provider_gate" in text_:
            assert not any(h in text_ for h in helpers), p.name
    assert "market_data.lease" not in (ROOT / "tradeplat/market_data/provider_clearance.py").read_text("utf-8")


def test_the_clearance_code_imports_no_http_or_socket_library():
    for path in (ROOT / "tradeplat/market_data/provider_clearance.py", ROOT / "scripts/clear_provider_block.py"):
        src = path.read_text(encoding="utf-8")
        assert not any(w in src for w in ("import httpx", "import requests", "import urllib", "import socket"))


# ---------------- part 2: real PostgreSQL (skipped locally, required in CI) ----------------

@pytest.fixture
def engine(postgres_db):
    e = create_engine(postgres_db)
    yield e
    e.dispose()


def sql(engine, statement, **params):
    with engine.begin() as c:
        result = c.execute(text(statement), params)
        return result.all() if result.returns_rows else []


BLOCKED = ("UPDATE provider_state SET manual_block = true, ban_until = clock_timestamp() + interval '1 hour', "
           "cooldown_until = clock_timestamp() + interval '5 minutes', strikes = 2, last_restriction_kind = 'GEO', "
           "last_http_status = 451, last_restriction_at = clock_timestamp(), requested_wait_s = 600, "
           "in_flight_holder = 'h1', in_flight_epoch = 5, in_flight_until = clock_timestamp() + interval '1 minute' "
           "WHERE provider = 'binance_spot'")
SNAP = ("SELECT manual_block, ban_until, cooldown_until, strikes, last_restriction_kind, last_http_status, "
        "last_restriction_at, in_flight_holder, in_flight_epoch, in_flight_until FROM provider_state "
        "WHERE provider = 'binance_spot'")


def test_pg_clears_only_the_block_and_writes_one_audit_row(engine):
    sql(engine, BLOCKED)
    before = sql(engine, SNAP)[0]
    audit_id = call(engine)
    after = sql(engine, SNAP)[0]
    assert before[0] is True and after[0] is False
    assert after[1:] == before[1:]  # ban, cooldown, strikes, history, marker and epoch untouched
    assert sql(engine, "SELECT requested_wait_s FROM provider_state "
                       "WHERE provider = 'binance_spot'")[0][0] is None  # diagnostic only
    rows = sql(engine, "SELECT id, provider, action, operator, reason, previous_manual_block, new_manual_block, "
                       "created_at <= clock_timestamp() FROM provider_state_audit")
    assert rows == [(audit_id, "binance_spot", "CLEAR_MANUAL_BLOCK", "alice", "legal review finished",
                     True, False, True)]


def test_pg_a_second_clearance_is_refused_and_writes_no_second_audit_row(engine):
    sql(engine, BLOCKED)
    call(engine)
    with pytest.raises(ClearanceRefused, match="no active manual block"):
        call(engine)
    assert sql(engine, "SELECT count(*) FROM provider_state_audit")[0][0] == 1


def test_pg_no_block_means_refusal_and_nothing_written(engine):
    with pytest.raises(ClearanceRefused, match="no active manual block"):
        call(engine)
    assert sql(engine, "SELECT count(*) FROM provider_state_audit")[0][0] == 0


def test_pg_an_audit_failure_rolls_the_clearance_back(engine):
    sql(engine, BLOCKED)
    sql(engine, "ALTER TABLE provider_state_audit RENAME TO provider_state_audit_hidden")
    try:
        with pytest.raises(ProviderGateUnavailable, match="nothing was changed"):
            call(engine)
        assert sql(engine, "SELECT manual_block FROM provider_state WHERE provider = 'binance_spot'")[0][0] is True
    finally:
        sql(engine, "ALTER TABLE provider_state_audit_hidden RENAME TO provider_state_audit")


def test_pg_a_missing_row_fails_closed_and_is_not_recreated(engine):
    sql(engine, "DELETE FROM provider_state")
    with pytest.raises(ProviderGateUnavailable):
        call(engine)
    assert sql(engine, "SELECT count(*) FROM provider_state")[0][0] == 0
    assert sql(engine, "SELECT count(*) FROM provider_state_audit")[0][0] == 0


def test_pg_the_audit_table_rejects_a_row_that_does_not_clear_a_block(engine):
    for previous, new in ((True, True), (False, False), (False, True)):
        with pytest.raises(Exception, match="clears_a_block"):
            sql(engine, "INSERT INTO provider_state_audit (provider, action, operator, reason, created_at, "
                        "previous_manual_block, new_manual_block) VALUES ('binance_spot', 'CLEAR_MANUAL_BLOCK', 'a', "
                        "'r', clock_timestamp(), :p, :n)", p=previous, n=new)


# --- C8d-1b: the shared throwaway-database wipe (offline; no connection is ever made) ---

def test_wipe_refuses_an_unguarded_url_before_touching_anything(monkeypatch):
    from tests import conftest
    from tests.pg_guard import UnsafeTestDatabase

    monkeypatch.delenv("TEST_POSTGRES_DISPOSABLE", raising=False)
    monkeypatch.setattr(conftest, "create_engine", lambda *a, **k: pytest.fail("connected before the guard"))
    for url in ("postgresql+psycopg://u:p@localhost:5432/ci", "postgresql+psycopg://u:p@db.example.com:5432/ci"):
        with pytest.raises(UnsafeTestDatabase):
            conftest.wipe(url)


def test_the_wipe_resets_only_the_two_new_provider_rows():
    from tests import conftest

    sql_text = conftest.CLEAR_NEW_PROVIDER_ROWS
    assert conftest.NEW_PROVIDER_ROWS == ("coingecko_rest_metadata", "binance_ws_notify")
    assert all(f"'{p}'" in sql_text for p in conftest.NEW_PROVIDER_ROWS)
    assert "binance_spot" not in sql_text and "DELETE" not in sql_text.upper()
    assert sql_text.count("WHERE provider IN") == 1
