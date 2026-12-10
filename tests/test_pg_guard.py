"""The test-database guard: pure string checks with fake URLs. No database is ever contacted."""
import pytest

from tests import conftest
from tests.pg_guard import UnsafeTestDatabase, validate_test_postgres_url

GOOD = "postgresql+psycopg://ci:s3cret-pw@localhost:5432/ci"
OK_ENV = {"TEST_POSTGRES_DISPOSABLE": "wipe-ci"}


def refused(url, env=OK_ENV):
    with pytest.raises(UnsafeTestDatabase) as e:
        validate_test_postgres_url(url, env)
    return str(e.value)


def test_a_loopback_named_authorised_target_passes():
    assert validate_test_postgres_url(GOOD, OK_ENV) == GOOD
    url = "postgresql://u:p@127.0.0.1:5433/test_gate"
    assert validate_test_postgres_url(url, {"TEST_POSTGRES_DISPOSABLE": "wipe-test_gate"}) == url
    assert validate_test_postgres_url("postgresql+psycopg://u:p@[::1]/ci", OK_ENV)


@pytest.mark.parametrize("url", [None, "", "   "])
def test_missing_url_is_refused(url):
    assert "missing" in refused(url)


@pytest.mark.parametrize("url", ["not a url", "postgresql+psycopg://", "postgresql+psycopg://u:p@:::/ci"])
def test_malformed_or_hostless_urls_are_refused(url):
    refused(url)


@pytest.mark.parametrize("url", ["mysql://u:p@localhost/ci", "sqlite:///x.db", "postgresql+asyncpg://u:p@localhost/ci"])
def test_other_drivers_are_refused(url):
    assert "accepted" in refused(url)


@pytest.mark.parametrize("host", ["db.example.com", "10.0.0.5", "192.168.1.2", "localhost.evil.com"])
def test_remote_hosts_are_refused(host):
    assert "loopback" in refused(f"postgresql+psycopg://u:p@{host}:5432/ci")


def test_localhost_without_authorisation_is_refused():
    for env in ({}, {"TEST_POSTGRES_DISPOSABLE": ""}, {"TEST_POSTGRES_DISPOSABLE": "1"},
                {"TEST_POSTGRES_DISPOSABLE": "wipe-other"}, {"TEST_POSTGRES_DISPOSABLE": "yes"}):
        assert "authoris" in refused(GOOD, env)


def test_ci_true_is_not_an_authorisation():
    assert "authoris" in refused(GOOD, {"CI": "true"})


@pytest.mark.parametrize("url", ["postgresql+psycopg://u:p@localhost:5432,db.example.com:5432/ci",
                                 "postgresql+psycopg://u:p@localhost,remote/ci"])
def test_several_hosts_are_refused(url):
    refused(url)


@pytest.mark.parametrize("query", ["host=db.example.com", "hostaddr=10.0.0.1", "host=/var/run/postgresql",
                                   "service=prod", "options=-c%20x", "sslmode=require"])
def test_connection_parameters_are_refused(query):
    assert "parameters" in refused(f"{GOOD}?{query}")


@pytest.mark.parametrize("url", ["postgresql+psycopg://u:p@/ci", "postgresql+psycopg://u:p@%2Fvar%2Frun%2Fpostgresql/ci",
                                 "postgresql+psycopg://u:p@/ci?host=/tmp"])
def test_unix_sockets_and_default_hosts_are_refused(url):
    refused(url)


@pytest.mark.parametrize("name", ["tradeplat", "postgres", "prod", "ci2", "test_", "TEST_x", "test-x", "template1", ""])
def test_unexpected_database_names_are_refused(name):
    env = {"TEST_POSTGRES_DISPOSABLE": f"wipe-{name}"}  # even a matching marker cannot rescue a bad name
    assert "name" in refused(f"postgresql+psycopg://u:p@localhost:5432/{name}", env)


@pytest.mark.parametrize("url", ["postgresql+psycopg://u:SuperSecret9@evil.example.com/ci",
                                 "postgresql+psycopg://u:SuperSecret9@localhost/prod",
                                 "postgresql+psycopg://u:SuperSecret9@localhost/ci?host=x",
                                 "postgresql+psycopg://u:SuperSecret9@localhost,b/ci"])
def test_messages_never_contain_credentials_or_the_url(url):
    msg = refused(url, {})
    assert "SuperSecret9" not in msg and "evil.example" not in msg and "localhost" not in msg


# ---- the fixtures call it before anything destructive ----

def run_fixture_helper(monkeypatch, url, env):
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.delenv("TEST_POSTGRES_DISPOSABLE", raising=False)
    monkeypatch.setenv("TEST_POSTGRES_URL", url)
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    return conftest.test_postgres_url()


def test_the_helper_fails_instead_of_returning_an_unsafe_url(monkeypatch):
    with pytest.raises(pytest.fail.Exception) as e:
        run_fixture_helper(monkeypatch, "postgresql+psycopg://u:SuperSecret9@db.example.com/ci", OK_ENV)
    assert "SuperSecret9" not in str(e.value)
    with pytest.raises(pytest.fail.Exception):
        run_fixture_helper(monkeypatch, GOOD, {"CI": "true"})  # CI=true alone is no authorisation


def test_the_helper_returns_an_authorised_url(monkeypatch):
    assert run_fixture_helper(monkeypatch, GOOD, OK_ENV) == GOOD


def test_unset_url_skips_locally_and_fails_in_ci(monkeypatch):
    monkeypatch.delenv("TEST_POSTGRES_URL", raising=False)
    monkeypatch.delenv("CI", raising=False)
    with pytest.raises(pytest.skip.Exception):
        conftest.test_postgres_url()
    monkeypatch.setenv("CI", "true")
    with pytest.raises(pytest.fail.Exception):
        conftest.test_postgres_url()


@pytest.mark.parametrize("fixture", ["empty_db", "postgres_db"])
def test_validation_runs_before_any_downgrade(fixture, monkeypatch):
    import inspect
    src = inspect.getsource(getattr(conftest, fixture).__wrapped__ if hasattr(getattr(conftest, fixture), "__wrapped__")
                            else getattr(conftest, fixture))
    assert src.index("test_postgres_url()") < src.index("wipe(url)")  # wipe() is the only downgrade the fixtures use
    assert "command.downgrade" not in src and "command.downgrade" in inspect.getsource(conftest.wipe)
    assert "os.environ.get" not in src  # no second, unchecked read of the variable


def test_the_database_url_is_never_a_fallback():
    import inspect
    assert "DATABASE_URL" not in inspect.getsource(conftest) + inspect.getsource(validate_test_postgres_url)


# ---- CI integration and the network allowlist ----

def test_the_ci_workflow_url_and_marker_satisfy_the_guard():
    import re
    from pathlib import Path
    text = (Path(conftest.ROOT) / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    url = re.search(r"^\s+TEST_POSTGRES_URL:\s*(\S+)\s*$", text, re.M).group(1)
    marker = re.search(r"^\s+TEST_POSTGRES_DISPOSABLE:\s*(\S+)", text, re.M).group(1)
    assert url == "postgresql+psycopg://ci:ci-throwaway@localhost:5432/ci"
    assert validate_test_postgres_url(url, {"TEST_POSTGRES_DISPOSABLE": marker}) == url
    assert text.count("TEST_POSTGRES_DISPOSABLE") == 1 and "wipe-ci" in text


@pytest.mark.parametrize("url", ["postgresql+psycopg://u:p@db.example.com:5432/ci", "postgresql://u:p@10.1.2.3/ci",
                                 GOOD, ""])
def test_a_postgres_url_never_widens_the_network_allowlist(monkeypatch, url):
    monkeypatch.setenv("TEST_POSTGRES_URL", url)
    assert conftest._local_hosts() == {"localhost", "127.0.0.1", "::1"}


def test_a_remote_postgres_url_host_is_still_blocked_by_the_socket_guard(monkeypatch):
    import socket
    monkeypatch.setenv("TEST_POSTGRES_URL", "postgresql+psycopg://u:p@db.example.com:5432/ci")
    # the autouse guard computed its allowlist before this test set the variable, so recompute it the same way
    assert "db.example.com" not in conftest._local_hosts()
    with pytest.raises(RuntimeError):
        socket.getaddrinfo("db.example.com", 5432)
