"""The on/off commands for Binance public data. PostgreSQL only (CI); nothing is ever requested from Binance."""
import io

from sqlalchemy import create_engine

from tradeplat.market_data.network_binance import open_binance_session
from tradeplat.market_data.network_cli import main, read_identity
from tradeplat.market_data.providers.base import GateOutcome


def run(url, path, *argv):
    out, err = io.StringIO(), io.StringIO()
    code = main(list(argv), database_url=url, id_path=path, out=out, err=err)
    return code, out.getvalue() + err.getvalue()


ALLOW = ("allow", "--reason", "controlled public data trial", "--confirm", "ALLOW")
REVOKE = ("revoke", "--reason", "trial is finished now", "--confirm", "REVOKE")


def test_sqlite_is_refused(db_url, tmp_path):
    code, text = run(db_url, tmp_path / "id", *ALLOW)
    assert code == 2 and "UnsupportedBackend" in text and not (tmp_path / "id").exists()


def test_allow_and_revoke_change_what_the_gate_answers(postgres_db, tmp_path):
    path = tmp_path / "id"
    assert "never allowed" in run(postgres_db, path, "status")[1]
    assert run(postgres_db, path, *ALLOW)[0] == 0
    assert "ON, until" in run(postgres_db, path, "status")[1]
    assert "already ON" in run(postgres_db, path, *ALLOW)[1]

    engine = create_engine(postgres_db)
    try:
        session = open_binance_session(engine, read_identity(path))
        session._gate.check("/api/v3/time")  # permitted by the database alone; nothing is sent
        session._gate.finish(GateOutcome.SUCCESS)
        session.close()
    finally:
        engine.dispose()

    assert "OFF" in run(postgres_db, path, *REVOKE)[1]
    assert "OFF (REVOKED)" in run(postgres_db, path, "status")[1]
    assert "already OFF" in run(postgres_db, path, *REVOKE)[1]
    assert run(postgres_db, path, *ALLOW)[0] == 0  # a new epoch after a revocation


def test_a_database_from_another_installation_is_refused(postgres_db, tmp_path):
    assert run(postgres_db, tmp_path / "one", *ALLOW)[0] == 0
    code, text = run(postgres_db, tmp_path / "two", *ALLOW)
    assert code == 2 and "another deployment" in text
