"""Races and failures around candles and corrections (2.1 follow-up: F1, F2, F4).

Every test here runs on SQLite and, when TEST_POSTGRES_URL is set (always in CI), on PostgreSQL 16.

"Two operators at once" is made deterministic: a hook lets a second, fully committed transaction run in the exact gap
between the first one's checks and its writes. That is the same interleaving two real connections can produce, and it
is the case the conditional UPDATEs exist for.
"""
from contextlib import contextmanager
from datetime import timedelta
from decimal import Decimal as D

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from tests.test_market_corrections import GOOD_REASON, KEY, audit_rows, make_conflict
from tests.test_market_data_validation import FETCHED, T0, H, candle
from tradeplat.db import CandleRow, MarketDataIssue, make_sessionmaker
from tradeplat.market_data import corrections
from tradeplat.market_data.corrections import keep_stored, replace_with_proposed
from tradeplat.market_data.repository import candle_json, row_to_candle, store_candles

WINNER_REASON = "The first operator checked the exchange and decided"
LOSER_REASON = "The second operator also checked the exchange page"


@pytest.fixture
def sessions(migrated_db):
    maker = make_sessionmaker(migrated_db)
    yield maker
    maker.kw["bind"].dispose()


def fire_once(monkeypatch, name, action):
    """Run `action` once, just before `corrections.<name>` is first called (the loser's first write)."""
    real, fired = getattr(corrections, name), []

    def wrapper(*args, **kwargs):
        if not fired:
            fired.append(True)
            action()
        return real(*args, **kwargs)

    monkeypatch.setattr(corrections, name, wrapper)


def decide(sessions, how, reason):
    with sessions() as s, s.begin():
        if how == "replace":
            replace_with_proposed(s, 1, 0, reason)
        else:
            keep_stored(s, 1, reason)


# --- F1: two operators, one issue ---

@pytest.mark.parametrize("winner", ["replace", "keep"])
@pytest.mark.parametrize("loser", ["replace", "keep"])
def test_two_operators_cannot_both_resolve_the_same_issue(sessions, monkeypatch, winner, loser):
    stored, proposed, issue_id = make_conflict(sessions)
    # the loser's first write is the candle update (replace) or the issue update (keep)
    fire_once(monkeypatch, "candle_json" if loser == "replace" else "_close",
              lambda: decide(sessions, winner, WINNER_REASON))
    with pytest.raises(ValueError, match="someone else"), sessions() as s, s.begin():
        (replace_with_proposed(s, issue_id, 0, LOSER_REASON) if loser == "replace"
         else keep_stored(s, issue_id, LOSER_REASON))
    with sessions() as s:
        issue = s.get(MarketDataIssue, issue_id)
        assert (issue.status, issue.resolution_reason) == ("RESOLVED", WINNER_REASON)  # the winner's decision stands
        (entry,) = audit_rows(s)  # exactly one: the failed attempt wrote none
        assert entry.detail["reason"] == WINNER_REASON
        row = s.get(CandleRow, KEY)
        if winner == "replace":
            assert (row.revision, row_to_candle(row)) == (2, proposed)
        else:  # the loser may have changed the candle before its issue update failed: that must be rolled back too
            assert (row.revision, row_to_candle(row)) == (1, stored)


def test_a_candle_corrected_between_the_check_and_the_write_is_not_overwritten(sessions, monkeypatch):
    stored, _, issue_id = make_conflict(sessions)

    def someone_else_bumps_the_revision():
        with sessions() as s, s.begin():
            s.get(CandleRow, KEY).revision = 2

    fire_once(monkeypatch, "candle_json", someone_else_bumps_the_revision)
    with pytest.raises(ValueError, match="someone else"), sessions() as s, s.begin():
        replace_with_proposed(s, issue_id, 0, GOOD_REASON)
    with sessions() as s:
        row = s.get(CandleRow, KEY)
        assert (row.revision, row.close) == (2, D("105"))  # only the other writer's change is there
        assert s.get(MarketDataIssue, issue_id).status == "OPEN"
        assert audit_rows(s) == []


# --- F1: a failure in ANY single step undoes the whole correction ---

@contextmanager
def blocked(engine, table, event):
    """Make the database itself refuse `event` ('UPDATE' / 'INSERT') on `table`, with a real trigger."""
    name = f"block_{table}_{event.lower()}"
    if engine.dialect.name == "sqlite":
        create = [f"CREATE TRIGGER {name} BEFORE {event} ON {table} BEGIN SELECT RAISE(ABORT, 'blocked by test'); END"]
        drop = [f"DROP TRIGGER {name}"]
    else:
        create = [f"CREATE FUNCTION {name}() RETURNS trigger LANGUAGE plpgsql "
                  "AS $$ BEGIN RAISE EXCEPTION 'blocked by test'; END $$",
                  f"CREATE TRIGGER {name} BEFORE {event} ON {table} FOR EACH ROW EXECUTE FUNCTION {name}()"]
        drop = [f"DROP TRIGGER {name} ON {table}", f"DROP FUNCTION {name}()"]
    with engine.begin() as c:
        for statement in create:
            c.execute(text(statement))
    try:
        yield
    finally:
        with engine.begin() as c:
            for statement in drop:
                c.execute(text(statement))


@pytest.mark.parametrize(("table", "event"), [
    ("candles", "UPDATE"), ("market_data_issues", "UPDATE"), ("audit_log", "INSERT")])
def test_a_database_failure_in_any_step_of_a_replacement_changes_nothing(sessions, table, event):
    stored, _, issue_id = make_conflict(sessions)
    with blocked(sessions.kw["bind"], table, event), pytest.raises(SQLAlchemyError), sessions() as s, s.begin():
        replace_with_proposed(s, issue_id, 0, GOOD_REASON)
    with sessions() as s:
        row = s.get(CandleRow, KEY)
        assert (row.revision, row_to_candle(row)) == (1, stored)
        assert s.get(MarketDataIssue, issue_id).status == "OPEN"
        assert audit_rows(s) == []


@pytest.mark.parametrize(("table", "event"), [("market_data_issues", "UPDATE"), ("audit_log", "INSERT")])
def test_a_database_failure_in_any_step_of_keeping_the_stored_candle_changes_nothing(sessions, table, event):
    stored, _, issue_id = make_conflict(sessions)
    with blocked(sessions.kw["bind"], table, event), pytest.raises(SQLAlchemyError), sessions() as s, s.begin():
        keep_stored(s, issue_id, GOOD_REASON)
    with sessions() as s:
        assert row_to_candle(s.get(CandleRow, KEY)) == stored
        assert s.get(MarketDataIssue, issue_id).status == "OPEN"
        assert audit_rows(s) == []


# --- F2: what the repository does today when two writers insert the same slot ---

def test_same_slot_insert_race_fails_the_losers_whole_batch_and_overwrites_nothing(sessions, monkeypatch):
    winner = candle(source="winner", close=D("999"), high=D("999"))
    loser_candles = [candle(source="loser"), candle(open_time_ms=T0 - H, provider_close_time_ms=T0 - 1)]
    loser = sessions()
    real_add_all = loser.add_all

    def other_writer_commits_first(rows):
        with sessions() as w, w.begin():
            store_candles(w, [winner])
        real_add_all(rows)

    monkeypatch.setattr(loser, "add_all", other_writer_commits_first)
    with pytest.raises(IntegrityError), loser.begin():
        store_candles(loser, loser_candles)
    loser.close()
    with sessions() as s:
        # nothing overwritten, nothing half-stored
        assert [r.source for r in s.scalars(select(CandleRow))] == ["winner"]
        assert s.scalar(select(MarketDataIssue.id)) is None  # the failed attempt recorded nothing (known; 2.3 retries)
    # What 2.3 must do: retry in a fresh transaction. The same data then lands (or is recorded), never lost.
    with sessions() as s, s.begin():
        result = store_candles(s, loser_candles)
    assert (result.inserted, result.conflicts_with_stored) == (1, 1)
    with sessions() as s:
        (issue,) = s.scalars(select(MarketDataIssue)).all()
        assert issue.proposed_values[0]["source"] == "loser" and issue.stored_values["source"] == "winner"


# --- F4: a conflict against a corrected candle is a new question ---

def test_a_conflict_against_a_new_revision_opens_a_new_issue_even_with_the_same_proposal(sessions):
    original = candle(source="original")
    other = candle(source="other", close=D("106"), high=D("111"), fetched_at=FETCHED + timedelta(minutes=5))

    def store(c):
        with sessions() as s, s.begin():
            store_candles(s, [c])

    def resolve(issue_id, reason):
        with sessions() as s, s.begin():
            replace_with_proposed(s, issue_id, 0, reason)

    store(original)
    store(other)  # issue 1: stored `original` (rev 1), proposed `other`
    resolve(1, "Round one: the exchange website shows the proposed value")  # stored is now `other` (rev 2)
    store(original)  # issue 2: stored `other` (rev 2), proposed `original`
    resolve(2, "Round two: the exchange corrected itself back again")  # stored is `original` again (rev 3)
    store(other)  # the SAME proposal as issue 1, but against revision 3
    with sessions() as s:
        issues = s.scalars(select(MarketDataIssue).order_by(MarketDataIssue.id)).all()
        assert [(i.id, i.status, i.occurrences) for i in issues] == [(1, "RESOLVED", 1), (2, "RESOLVED", 1),
                                                                     (3, "OPEN", 1)]
        assert issues[2].stored_values["revision"] == 3
        assert issues[2].proposed_values == [candle_json(other)] == issues[0].proposed_values
    # ...and repeating it against that same revision only counts occurrences
    store(other.model_copy(update={"fetched_at": FETCHED + timedelta(hours=2)}))
    store(other.model_copy(update={"fetched_at": FETCHED + timedelta(hours=3)}))
    with sessions() as s:
        issues = s.scalars(select(MarketDataIssue).order_by(MarketDataIssue.id)).all()
        assert [(i.status, i.occurrences) for i in issues] == [("RESOLVED", 1), ("RESOLVED", 1), ("OPEN", 3)]


def test_a_repeat_against_the_same_revision_still_just_counts(sessions):
    """The occurrence tracking that existed before is unchanged for conflicts against an uncorrected candle."""
    with sessions() as s, s.begin():
        store_candles(s, [candle()])
    for minutes in (5, 10, 15):
        with sessions() as s, s.begin():
            store_candles(s, [candle(close=D("106"), fetched_at=FETCHED + timedelta(minutes=minutes))])
    with sessions() as s:
        (issue,) = s.scalars(select(MarketDataIssue)).all()
        assert issue.occurrences == 3
