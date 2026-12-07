import io
import subprocess
import sys

import pytest
from sqlalchemy import create_engine, inspect, select

from tests.test_market_corrections import GOOD_REASON, KEY, audit_rows, make_conflict
from tests.test_market_corrections import sessions as sessions  # noqa: F401  (the fixture)
from tradeplat.core.config import ROOT
from tradeplat.db import CandleRow, MarketDataIssue
from tradeplat.market_data.cli import EXIT_DATABASE, EXIT_OK, EXIT_REFUSED, main


def run(sessions, *argv):
    out, err = io.StringIO(), io.StringIO()
    code = main(list(argv), sessions=sessions, out=out, err=err)
    return code, out.getvalue(), err.getvalue()


def test_list_and_show_are_read_only_and_show_both_versions(sessions):
    make_conflict(sessions)
    code, out, _ = run(sessions, "issues", "list")
    assert code == EXIT_OK and "conflicting_candle" in out and "binance/BTCUSDT/1h" in out and "OPEN" in out
    code, out, _ = run(sessions, "issues", "show", "1")
    assert code == EXIT_OK
    assert "STORED (original, kept permanently)" in out and "PROPOSED [0]" in out
    assert "close: 106   <- stored: 105" in out  # the difference is pointed out
    with sessions() as s:
        assert s.get(CandleRow, KEY).revision == 1 and audit_rows(s) == []


def test_list_filters_by_status_and_reports_when_empty(sessions):
    assert run(sessions, "issues", "list")[1].strip() == "no issues"
    make_conflict(sessions)
    assert run(sessions, "issues", "list", "--status", "resolved")[1].strip() == "no issues"
    run(sessions, "resolve", "1", "--keep-stored", "--reason", GOOD_REASON)
    assert "RESOLVED" in run(sessions, "issues", "list", "--status", "all")[1]
    assert "RESOLVED as KEPT_STORED by local-operator" in run(sessions, "issues", "show", "1")[1]


def test_showing_a_missing_issue_is_refused(sessions):
    code, _, err = run(sessions, "issues", "show", "99")
    assert code == EXIT_REFUSED and "does not exist" in err


def test_resolve_keep_stored(sessions):
    make_conflict(sessions)
    code, out, _ = run(sessions, "resolve", "1", "--keep-stored", "--reason", GOOD_REASON)
    assert code == EXIT_OK and "stored candle was kept" in out
    with sessions() as s:
        assert s.get(CandleRow, KEY).revision == 1
        assert [(a.actor, a.action) for a in audit_rows(s)] == [("local-operator", "market_issue_closed")]


def test_replacing_a_candle_needs_the_issue_id_repeated(sessions):
    make_conflict(sessions)
    for extra in ([], ["--confirm-issue-id", "2"]):
        code, _, err = run(sessions, "resolve", "1", "--use-proposed", "0", "--reason", GOOD_REASON, *extra)
        assert code == EXIT_REFUSED and "--confirm-issue-id" in err
    with sessions() as s:
        assert s.get(CandleRow, KEY).revision == 1 and audit_rows(s) == []
        assert s.scalar(select(MarketDataIssue.status)) == "OPEN"


def test_replacing_a_candle_end_to_end(sessions):
    make_conflict(sessions)
    code, out, _ = run(sessions, "resolve", "1", "--use-proposed", "0", "--reason", GOOD_REASON,
                       "--confirm-issue-id", "1")
    assert code == EXIT_OK and "revision 2" in out
    with sessions() as s:
        row = s.get(CandleRow, KEY)
        assert (str(row.close), row.revision) == ("106", 2)
        (entry,) = audit_rows(s)
        assert (entry.actor, entry.action) == ("local-operator", "market_candle_corrected")


def test_a_weak_reason_is_refused_and_nothing_changes(sessions):
    make_conflict(sessions)
    code, _, err = run(sessions, "resolve", "1", "--use-proposed", "0", "--reason", "fix", "--confirm-issue-id", "1")
    assert code == EXIT_REFUSED and "too short" in err
    with sessions() as s:
        assert s.get(CandleRow, KEY).revision == 1 and audit_rows(s) == []


@pytest.mark.parametrize("flag", ["--actor", "--user", "--resolved-by"])
def test_there_is_no_way_to_name_another_actor(sessions, flag):
    make_conflict(sessions)
    with pytest.raises(SystemExit) as exit_info:
        run(sessions, "resolve", "1", "--keep-stored", "--reason", GOOD_REASON, flag, "someone-else")
    assert exit_info.value.code == 2
    with sessions() as s:
        assert audit_rows(s) == []


def test_exactly_one_decision_is_required(sessions):
    make_conflict(sessions)
    for argv in (["resolve", "1", "--reason", GOOD_REASON],
                 ["resolve", "1", "--keep-stored", "--use-proposed", "0", "--reason", GOOD_REASON]):
        with pytest.raises(SystemExit):
            run(sessions, *argv)


def test_the_cli_refuses_an_unmigrated_database(tmp_path, monkeypatch):
    url = f"sqlite:///{tmp_path / 'empty.db'}"
    monkeypatch.setenv("DATABASE_URL", url)
    err = io.StringIO()
    assert main(["issues", "list"], err=err) == EXIT_DATABASE
    assert "alembic upgrade head" in err.getvalue()
    engine = create_engine(url)
    assert inspect(engine).get_table_names() == []  # the CLI did not migrate it
    engine.dispose()


def test_module_entry_point_runs():
    done = subprocess.run([sys.executable, "-m", "tradeplat.market_data", "--help"], cwd=ROOT, capture_output=True,  # noqa: S603
                          text=True, timeout=60, check=False)
    assert done.returncode == 0 and "resolve" in done.stdout and "issues" in done.stdout
