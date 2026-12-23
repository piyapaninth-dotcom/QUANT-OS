"""GET /paper/portfolio and /paper/risk (M7 step 2b/3), with the shipped config/paper.toml."""
from decimal import Decimal as D

import pytest
from fastapi.testclient import TestClient

import tradeplat.api.main as api
from tests.conftest import NOW, proposal_dict
from tests.test_paper_exchange_journal import BAR0, H, _market, submit
from tests.test_paper_journal_sql import sql_make
from tests.test_paper_numeric import POL, _bar
from tradeplat.api.main import create_app
from tradeplat.core.config import ROOT, Settings
from tradeplat.core.schemas import TradeProposal
from tradeplat.paper.fills import OrderType
from tradeplat.paper.journal_sql import SqlJournal
from tradeplat.paper.paper_config import load_paper_config
from tradeplat.paper.portfolio import risk_view

AUTH = {"Authorization": "Bearer op-secret"}
PATHS = ("/paper/portfolio", "/paper/risk")
SHIPPED = ROOT / "config" / "paper.toml"


def client(url, **kw):
    s = Settings(_env_file=None, app_env="test", database_url=url, operator_token="op-secret", **kw)
    return TestClient(create_app(s))


def test_shipped_config_matches_the_policy_the_tests_write_under():
    c = load_paper_config(SHIPPED)
    assert c.policy().fingerprint == POL.fingerprint and c.participation == D("0.1")


def test_numbers_and_no_side_effects(cfg, migrated_db):
    ex, j, sm, _ = sql_make(cfg, migrated_db)
    submit(ex)
    ex.on_bar(_bar(0, *BAR0))

    def stored():
        k = SqlJournal.load(sm)
        return k.epoch, k.head_hash, len(k.entries)

    before = stored()
    with client(migrated_db) as c:
        for path in PATHS:
            assert c.get(path).status_code == 401
        p, r = (c.get(path, headers=AUTH).json() for path in PATHS)
    assert stored() == before
    assert p["cash"] == format(ex.cash, "f") and p["valuation"] == "stale"  # a bar close is never "now"
    equity, value = D(p["equity"]), D(p["positions"][0]["value"])
    total = r["limits"]["total_exposure"]
    assert 0 <= value * 100 / equity - D(total["used_pct"]) < D("0.000001") and total["limit_pct"] == "50"
    assert total["reached"] is (value * 100 > 50 * equity)
    assert r["limits"]["positions"] == {"used": 1, "limit": 3, "reached": False}
    peak = max(D(10_000), equity)
    assert 0 <= (peak - equity) * 100 / peak - D(r["drawdown_pct"]) < D("0.000001")
    assert r["kill_switch"] is False and r["events"] == []


def test_a_rejected_order_is_listed(cfg, migrated_db):
    ex, *_ = sql_make(cfg, migrated_db)
    far = proposal_dict(proposed_stop_loss="1000")  # losing this much breaks the per-trade risk budget
    ex.submit_entry(TradeProposal(**far), _market("0.001", "0.1"), kind=OrderType.LIMIT, now=NOW, marks={})
    assert ex.risk_events
    with client(migrated_db) as c:
        (event,) = c.get("/paper/risk", headers=AUTH).json()["events"]
    assert event["violations"] == list(ex.risk_events[0].violations)


@pytest.mark.parametrize("change", [
    ('participation = "0.1"', "participation = 0.1"), ('participation = "0.1"', 'participation = "2"'),
    ('participation = "0.1"', 'participation = "NaN"'), ("schema_version = 1", "schema_version = 2"),
    ("schema_version = 1", "schema_version = 1\nextra = 1"), ('quote_quantum = "0.00000001"', 'quote_quantum = "3"')])
def test_a_bad_or_missing_config_is_503(cfg, migrated_db, tmp_path, change):
    sql_make(cfg, migrated_db)
    bad = tmp_path / "paper.toml"
    text = SHIPPED.read_text(encoding="utf-8")
    assert change[0] in text
    bad.write_text(text.replace(*change), encoding="utf-8")
    for path in (bad, tmp_path / "absent.toml"):
        with client(migrated_db, paper_config_path=path) as c:
            assert [c.get(p, headers=AUTH).status_code for p in PATHS] == [503, 503]
            assert c.get(PATHS[0]).status_code == 401


def test_a_config_the_journal_was_not_written_under_is_409(cfg, migrated_db, tmp_path):
    sql_make(cfg, migrated_db)
    other = tmp_path / "paper.toml"
    other.write_text(SHIPPED.read_text(encoding="utf-8").replace('"0.1"', '"0.2"'), encoding="utf-8")
    with client(migrated_db, paper_config_path=other) as c:
        assert [c.get(p, headers=AUTH).status_code for p in PATHS] == [409, 409]


def test_a_changed_risk_config_is_409(cfg, migrated_db, tmp_path):
    sql_make(cfg, migrated_db)
    edited = tmp_path / "risk.toml"
    edited.write_bytes((ROOT / "config" / "risk.toml").read_bytes() + b"\n# edited\n")
    with client(migrated_db, risk_config_path=edited) as c:
        assert [c.get(p, headers=AUTH).status_code for p in PATHS] == [409, 409]
    with client(migrated_db) as c:
        assert [c.get(p, headers=AUTH).status_code for p in PATHS] == [200, 200]


def test_a_realized_loss_fills_the_daily_weekly_and_drawdown_limits(cfg, migrated_db):
    ex, j, *_ = sql_make(cfg, migrated_db)
    submit(ex)
    ex.on_bar(_bar(0, *BAR0))
    ex.close_position("BTCUSDT", NOW + 2 * H, action_id="m1", actor="ops")
    ex.on_bar(_bar(2, "99500", "99600", "99400", "99500"))
    loss = D(10_000) - ex.cash
    assert loss > 0 and not ex.positions["BTCUSDT"].qty
    r = risk_view(j, cfg, POL, participation=D("0.1"), allowed=frozenset(), now=NOW + 3 * H)
    for name, base in (("daily_loss", ex.cash), ("weekly_loss", ex.cash), ("drawdown", D(10_000))):
        row = r["limits"][name]
        assert 0 <= loss * 100 / base - D(row["used_pct"]) < D("0.000001") and row["reached"] is False, name
    assert r["limits"]["positions"]["used"] == 0 and r["loss_limits_reached"] == []
    tomorrow = risk_view(j, cfg, POL, participation=D("0.1"), allowed=frozenset(), now=NOW + 27 * H)
    assert tomorrow["limits"]["daily_loss"]["used_pct"] == "0"


def test_a_kill_switch_engaged_during_the_request_is_reported(cfg, migrated_db, monkeypatch):
    sql_make(cfg, migrated_db)
    with client(migrated_db) as c:
        def engage_midway(*a, **k):
            out = risk_view(*a, **k)
            assert c.post("/kill-switch/engage", json={"reason": "during a read"}).status_code == 200
            return out

        monkeypatch.setattr(api, "risk_view", engage_midway)
        r = c.get("/paper/risk", headers=AUTH).json()
    assert r["kill_switch"] is True and r["kill_switch_observed_at"] > r["provenance"]["as_of"]
