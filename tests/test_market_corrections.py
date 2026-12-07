"""The audited correction workflow: keep the stored candle, or replace it with a proposed version."""
import inspect
from datetime import timedelta
from decimal import Decimal as D

import pytest
from sqlalchemy import func, select

from tests.test_market_data_validation import FETCHED, T0, H, candle
from tradeplat.core.identity import LOCAL_OPERATOR
from tradeplat.core.timeframes import Timeframe as TF
from tradeplat.db import AuditLog, CandleRow, MarketDataIssue, as_utc, make_sessionmaker
from tradeplat.market_data import corrections
from tradeplat.market_data.corrections import Resolution, keep_stored, replace_with_proposed, validate_reason
from tradeplat.market_data.models import Exchange
from tradeplat.market_data.repository import candle_json, read_candles, row_to_candle, store_candles

KEY = ("binance", "BTCUSDT", "1h", T0)
GOOD_REASON = "Checked against the exchange website: the proposed close is correct"


@pytest.fixture
def sessions(migrated_db):
    maker = make_sessionmaker(migrated_db)
    yield maker
    maker.kw["bind"].dispose()


def make_conflict(sessions, **proposed_over):
    """Store a candle, then fetch a different version of it. Returns (stored, proposed, issue_id)."""
    stored = candle(source="first")
    proposed = candle(source="second", close=D("106"), high=D("111"), fetched_at=FETCHED + timedelta(minutes=5),
                      **proposed_over)
    with sessions() as s, s.begin():
        store_candles(s, [stored])
    with sessions() as s, s.begin():
        store_candles(s, [proposed])
    with sessions() as s:
        return stored, proposed, s.scalar(select(MarketDataIssue.id))


def audit_rows(s):
    return list(s.scalars(select(AuditLog).order_by(AuditLog.id)))


# --- reasons ---

@pytest.mark.parametrize("bad", ["", "   ", "ok", "fix it", "because", "aaaa aaaa aaaa aaaa", "x y z x y z x y z",
                                 "a" * 600])
def test_meaningless_reasons_are_refused(bad):
    with pytest.raises(ValueError):
        validate_reason(bad)


def test_a_real_reason_is_accepted_and_whitespace_is_tidied():
    assert validate_reason("  Exchange\n  confirmed   the later value ") == "Exchange confirmed the later value"
    assert validate_reason(GOOD_REASON) == GOOD_REASON


# --- replacing a candle ---

def test_replacement_updates_the_candle_closes_the_issue_and_writes_the_audit_entry(sessions):
    stored, proposed, issue_id = make_conflict(sessions)
    with sessions() as s, s.begin():
        result = replace_with_proposed(s, issue_id, 0, GOOD_REASON)
    assert (result.resolution, result.new_revision) == (Resolution.REPLACED_WITH_PROPOSED, 2)
    with sessions() as s:
        row = s.get(CandleRow, KEY)
        assert (row.close, row.high, row.source, row.revision) == (D("106"), D("111"), "second", 2)
        assert row_to_candle(row) == proposed
        issue = s.get(MarketDataIssue, issue_id)
        assert (issue.status, issue.resolution) == ("RESOLVED", "REPLACED_WITH_PROPOSED")
        assert issue.resolution_reason == GOOD_REASON
        assert (issue.resolved_by, as_utc(issue.resolved_at) is not None) == (LOCAL_OPERATOR, True)
        (entry,) = audit_rows(s)
        assert (entry.actor, entry.action) == ("local-operator", "market_candle_corrected")


def test_the_original_values_stay_on_file_after_a_correction(sessions):
    stored, proposed, issue_id = make_conflict(sessions)
    with sessions() as s, s.begin():
        replace_with_proposed(s, issue_id, 0, GOOD_REASON)
    with sessions() as s:
        issue = s.get(MarketDataIssue, issue_id)
        assert issue.stored_values == {**candle_json(stored), "revision": 1}  # untouched, permanently
        assert issue.proposed_values == [candle_json(proposed)]
        detail = audit_rows(s)[0].detail
        assert detail["original_values"] == {**candle_json(stored), "revision": 1}
        assert detail["new_values"] == {**candle_json(proposed), "revision": 2}


def test_the_audit_entry_has_everything_needed_to_reconstruct_the_correction(sessions):
    _, _, issue_id = make_conflict(sessions)
    with sessions() as s, s.begin():
        replace_with_proposed(s, issue_id, 0, GOOD_REASON)
    with sessions() as s:
        d = audit_rows(s)[0].detail
        assert (d["issue_id"], d["reason"], d["candidate"]) == (issue_id, GOOD_REASON, 0)
        assert d["decision"] == "REPLACED_WITH_PROPOSED"
        assert (d["exchange"], d["symbol"], d["timeframe"], d["open_time_ms"]) == KEY
        assert (d["old_revision"], d["new_revision"]) == (1, 2)
        assert d["original_values"]["close"] == "105" and d["new_values"]["close"] == "106"


def test_a_failure_during_replacement_rolls_everything_back(sessions, monkeypatch):
    stored, _, issue_id = make_conflict(sessions)

    def failing_audit(*args, **kwargs):
        raise RuntimeError("audit write failed")

    monkeypatch.setattr(corrections, "audit", failing_audit)
    with pytest.raises(RuntimeError, match="audit write failed"), sessions() as s, s.begin():
        replace_with_proposed(s, issue_id, 0, GOOD_REASON)
    with sessions() as s:
        assert row_to_candle(s.get(CandleRow, KEY)) == stored and s.get(CandleRow, KEY).revision == 1
        assert s.get(MarketDataIssue, issue_id).status == "OPEN"
        assert audit_rows(s) == []


def test_a_validation_failure_changes_nothing(sessions):
    _, _, issue_id = make_conflict(sessions)
    for call in (lambda s: replace_with_proposed(s, issue_id, 0, "ok"),  # reason too short
                 lambda s: replace_with_proposed(s, issue_id, 3, GOOD_REASON),  # no such candidate
                 lambda s: replace_with_proposed(s, 9999, 0, GOOD_REASON)):  # no such issue
        with pytest.raises(ValueError), sessions() as s, s.begin():
            call(s)
    with sessions() as s:
        assert s.get(CandleRow, KEY).revision == 1 and s.get(MarketDataIssue, issue_id).status == "OPEN"
        assert audit_rows(s) == []


def test_an_issue_can_only_be_resolved_once(sessions):
    _, _, issue_id = make_conflict(sessions)
    with sessions() as s, s.begin():
        replace_with_proposed(s, issue_id, 0, GOOD_REASON)
    for call in (replace_with_proposed, lambda s, i, c, r: keep_stored(s, i, r)):
        with pytest.raises(ValueError, match="already RESOLVED"), sessions() as s, s.begin():
            call(s, issue_id, 0, GOOD_REASON)
    with sessions() as s:
        assert s.get(CandleRow, KEY).revision == 2 and len(audit_rows(s)) == 1


def test_a_stale_issue_cannot_overwrite_a_candle_that_changed_since(sessions):
    _, _, issue_id = make_conflict(sessions)
    with sessions() as s, s.begin():  # someone else corrects the candle first, by other means
        s.get(CandleRow, KEY).revision = 2
    with pytest.raises(ValueError, match="stale"), sessions() as s, s.begin():
        replace_with_proposed(s, issue_id, 0, GOOD_REASON)
    with sessions() as s:
        assert s.get(CandleRow, KEY).close == D("105") and s.get(MarketDataIssue, issue_id).status == "OPEN"


def test_only_conflicts_with_a_stored_candle_can_replace_one(sessions):
    from tests.test_market_data_validation import NOW
    from tradeplat.market_data.repository import store_batch
    from tradeplat.market_data.validation import normalize_batch
    with sessions() as s, s.begin():
        store_batch(s, normalize_batch([candle(high=D("1"))], NOW))  # an invalid_candle issue
    with sessions() as s:
        issue_id = s.scalar(select(MarketDataIssue.id))
    with pytest.raises(ValueError, match="conflicting_candle"), sessions() as s, s.begin():
        replace_with_proposed(s, issue_id, 0, GOOD_REASON)


def test_replacing_with_an_identical_or_invalid_candidate_is_refused(sessions):
    stored, _, issue_id = make_conflict(sessions)
    with sessions() as s, s.begin():  # corrupt the recorded proposal: now it equals the stored candle
        s.get(MarketDataIssue, issue_id).proposed_values = [candle_json(stored)]
    with pytest.raises(ValueError, match="identical"), sessions() as s, s.begin():
        replace_with_proposed(s, issue_id, 0, GOOD_REASON)
    with sessions() as s, s.begin():  # ...and now a structurally invalid proposal
        s.get(MarketDataIssue, issue_id).proposed_values = [{**candle_json(stored), "high": "1"}]
    with pytest.raises(ValueError, match="invalid"), sessions() as s, s.begin():
        replace_with_proposed(s, issue_id, 0, GOOD_REASON)


def test_a_second_conflict_on_a_corrected_candle_is_a_new_issue_with_its_own_history(sessions):
    _, first_proposal, first_issue = make_conflict(sessions)
    with sessions() as s, s.begin():
        replace_with_proposed(s, first_issue, 0, GOOD_REASON)
    third = candle(source="third", close=D("107"), high=D("112"), fetched_at=FETCHED + timedelta(minutes=9))
    with sessions() as s, s.begin():
        store_candles(s, [third])
    with sessions() as s:
        second_issue = s.scalars(select(MarketDataIssue).where(MarketDataIssue.status == "OPEN")).one()
        assert second_issue.stored_values == {**candle_json(first_proposal), "revision": 2}
    with sessions() as s, s.begin():
        replace_with_proposed(s, second_issue.id, 0, "Second review also confirmed the newest value")
    with sessions() as s:
        assert s.get(CandleRow, KEY).revision == 3 and len(audit_rows(s)) == 2
        assert s.get(MarketDataIssue, first_issue).stored_values["close"] == "105"  # first original, still there


# --- keeping the stored candle ---

def test_keeping_the_stored_candle_closes_the_issue_and_touches_nothing_else(sessions):
    stored, _, issue_id = make_conflict(sessions)
    with sessions() as s, s.begin():
        result = keep_stored(s, issue_id, "Stored value matches two other exchanges, so it stays")
    assert (result.resolution, result.new_revision) == (Resolution.KEPT_STORED, None)
    with sessions() as s:
        assert row_to_candle(s.get(CandleRow, KEY)) == stored and s.get(CandleRow, KEY).revision == 1
        issue = s.get(MarketDataIssue, issue_id)
        assert (issue.status, issue.resolution, issue.resolved_by) == ("RESOLVED", "KEPT_STORED", "local-operator")
        (entry,) = audit_rows(s)
        assert (entry.actor, entry.action) == ("local-operator", "market_issue_closed")
        assert entry.detail["decision"] == "KEPT_STORED"


def test_a_repeat_of_a_resolved_conflict_does_not_reopen_it(sessions):
    stored, proposed, issue_id = make_conflict(sessions)
    with sessions() as s, s.begin():
        keep_stored(s, issue_id, "Stored value matches two other exchanges, so it stays")
    with sessions() as s, s.begin():
        again = candle(source="again", close=D("106"), high=D("111"), fetched_at=FETCHED + timedelta(hours=1))
        store_candles(s, [again])
    with sessions() as s:
        issue = s.get(MarketDataIssue, issue_id)
        assert (issue.status, issue.occurrences) == ("RESOLVED", 2)  # the decision stands; we only count it
        assert s.scalar(select(func.count()).select_from(MarketDataIssue)) == 1


# --- identity ---

def test_no_correction_function_accepts_an_actor():
    for fn in (keep_stored, replace_with_proposed):
        assert not {"actor", "user", "who", "identity", "resolved_by"} & set(inspect.signature(fn).parameters)


def test_the_actor_is_the_fixed_server_identity():
    from tradeplat.api import main
    assert LOCAL_OPERATOR == "local-operator" == main.LOCAL_OPERATOR  # one definition, shared with the API


def test_reading_candles_never_changes_revisions(sessions):
    _, _, _ = make_conflict(sessions)
    with sessions() as s:
        read_candles(s, Exchange.BINANCE, "BTCUSDT", TF.H1)
        assert s.get(CandleRow, KEY).revision == 1 and H > 0


# --- the same audit text on every database (PostgreSQL pads NUMERIC to 18 places) ---

def test_the_audit_entry_holds_canonical_number_text_on_every_database(sessions):
    stored = candle(source="first", close=D("105"), volume=D("12.5"), low=D("0.00000001"))
    proposed = candle(source="second", close=D("106"), volume=D("13"), low=D("0.00000001"), high=D("111"),
                      fetched_at=FETCHED + timedelta(minutes=5))
    with sessions() as s, s.begin():
        store_candles(s, [stored])
    with sessions() as s, s.begin():
        store_candles(s, [proposed])
    with sessions() as s:
        issue_id = s.scalar(select(MarketDataIssue.id))
    with sessions() as s, s.begin():
        replace_with_proposed(s, issue_id, 0, GOOD_REASON)
    with sessions() as s:
        (entry,) = audit_rows(s)
        original, new = entry.detail["original_values"], entry.detail["new_values"]
        assert (original["close"], original["volume"], original["low"]) == ("105", "12.5", "0.00000001")
        assert (new["close"], new["volume"], new["low"], new["high"]) == ("106", "13", "0.00000001", "111")
        for values in (original, new, s.get(MarketDataIssue, issue_id).stored_values):
            for field in ("open", "high", "low", "close", "volume"):
                text = values[field]
                assert "E" not in text and not (("." in text) and text.endswith("0")), (field, text)
