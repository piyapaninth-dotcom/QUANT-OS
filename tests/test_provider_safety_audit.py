"""Loop-10 audit: the safety claims about the provider gate work, as executable checks over the source tree.
Source scans and construction checks only: no database, no network."""
import ast
import re
from pathlib import Path

import httpx
import pytest
from sqlalchemy import create_engine

from tradeplat.core.config import ROOT
from tradeplat.market_data.provider_gate import PostgresRequestGate
from tradeplat.market_data.providers.base import ProviderGateUnavailable
from tradeplat.market_data.providers.binance.adapter import make_transport

APP = sorted((ROOT / "tradeplat").rglob("*.py"))
PROVIDERS = sorted((ROOT / "tradeplat" / "market_data" / "providers").rglob("*.py"))


def imports(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            found.add(node.module)
    return found


def test_the_providers_package_imports_no_database_code():
    assert PROVIDERS
    for path in PROVIDERS:
        bad = [m for m in imports(path)
               if m.split(".")[0] in {"sqlalchemy", "psycopg", "alembic"} or m == "tradeplat.db"
               or m.startswith(("tradeplat.market_data.provider_gate", "tradeplat.market_data.lease",
                                "tradeplat.market_data.repository"))]
        assert bad == [], path.name


def test_real_network_transports_are_refused_even_with_the_real_gate_class():
    gate = PostgresRequestGate(create_engine("postgresql+psycopg://nobody:none@localhost/none"))
    for real in (None, httpx.HTTPTransport()):
        with pytest.raises(ProviderGateUnavailable):
            make_transport(http_transport=real, gate=gate)


def test_the_retired_probe_has_no_reachable_network_path():
    probe = ROOT / "scripts" / "binance_probe.py"
    assert imports(probe) == {"sys"}
    assert not [p for p in (ROOT / "scripts").rglob("*.py") if "make_transport" in p.read_text(encoding="utf-8")]


def test_no_code_creates_a_provider_state_row():
    pattern = re.compile(r"INTO\s+provider_state|(?<!class )ProviderStateRow\(|\.add\(\s*ProviderStateRow", re.I)
    assert [p.name for p in APP if pattern.search(p.read_text(encoding="utf-8"))] == []


def test_the_gate_checks_ownership_in_every_check_call_and_never_resumes_a_lost_session():
    source = (ROOT / "tradeplat" / "market_data" / "provider_gate.py").read_text(encoding="utf-8")
    assert source.count("authorize_request(") == 1 and "def check" in source
    after_init = source.split("def ended")[1]  # everything after the constructor
    assert "_ended = True" in after_init and not re.search(r"_ended\s*=\s*False", after_init)  # nothing revives it


def test_an_unknown_outcome_never_clears_the_marker_in_code():
    source = (ROOT / "tradeplat" / "market_data" / "provider_gate.py").read_text(encoding="utf-8")
    finish = source.split("def finish(self, outcome")[1]
    assert finish.index("GateOutcome.UNKNOWN") < finish.index("_short_txn(")  # returns before any transaction


def test_there_is_no_live_ingestion_entry_point():
    sources = [*APP, *(ROOT / "scripts").rglob("*.py")]
    offenders = []
    for path in sources:
        text_ = path.read_text(encoding="utf-8")
        if path.name in {"ingestion_cycle.py"}:
            continue
        if re.search(r"asyncio\.run|schedule\.|apscheduler|BackgroundScheduler|sched\.scheduler|threading\.Thread",
                     text_):
            offenders.append(path.name)
    assert offenders == []
    assert not [p.name for p in sources if "run_ingestion_cycle" in p.read_text(encoding="utf-8")
                and p.name not in {"ingestion_cycle.py", "__init__.py", "cli.py"}]


def test_the_lease_module_knows_nothing_about_provider_state():
    text_ = (ROOT / "tradeplat" / "market_data" / "lease.py").read_text(encoding="utf-8")
    assert "provider_state" not in text_ and "ProviderState" not in text_ and "provider_gate" not in text_


def test_no_application_module_stores_a_secret_or_a_trading_name_in_the_new_files():
    for name in ("provider_state.py", "provider_gate.py"):
        text_ = (ROOT / "tradeplat" / "market_data" / name).read_text(encoding="utf-8").lower()
        for word in ("password", "apikey", "api_key", "secret", "signature", "/api/v3/order"):
            assert word not in text_, (name, word)
