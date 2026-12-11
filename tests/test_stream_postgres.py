"""M2-C7e: the scripted recovery path against real storage. Fake exchange, no network.

Tests taking `db` run on the SQLite stand-in (logic only) and on PostgreSQL in CI. Tests taking `engine` need real
PostgreSQL (expiry and fencing are server behaviour) and are skipped without it; here they are verified by CI only.
"""
import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from tests import test_backfill, test_lease, test_sync_writers
from tests.test_backfill import Fake, slot, stored_slots, want
from tests.test_ingestion_cycle import take_over
from tests.test_lease import expire, take
from tests.test_stream_integration import LAST, START, go
from tradeplat.db import CandleRow
from tradeplat.market_data import backfill as bf
from tradeplat.market_data.lease import CommitOutcomeUnknown, Lease
from tradeplat.market_data.stream_recovery import Phase

db = test_sync_writers.db
engine, quick = test_lease.engine, test_lease.quick
sqlite_engine, stand_in = test_lease.sqlite_engine, test_lease.stand_in


def stored_rows(db_):
    with Session(db_) as s:
        return s.scalar(select(func.count()).select_from(CandleRow))


def test_a_takeover_between_pages_keeps_the_first_page_and_the_next_holder_finishes_without_duplicates(db):
    fake = Fake()
    fake.on_klines = lambda n: take_over(db) if n == 2 else None  # while the second page is requested
    report, _ = go(db, START, fake=fake, window=2_500)
    assert report.final_state.phase is Phase.STOPPED and report.terminal_reason == "LEASE_LOST"
    assert not report.reached_live and stored_slots(db) == want(LAST - 2_499, LAST - 1_500)
    old = test_backfill.holder(db)
    new = Lease(old.name, old.holder_id, old.fencing_token + 1, old.expires_at)  # what the takeover wrote
    again, second = go(db, START, window=2_500, lease=new)
    assert again.reached_live and again.backfills[0].verified_repaired == 1_500
    assert [int(k["limit"]) for k in second.klines] == [1_000, 500]  # only what storage still lacked
    assert stored_slots(db) == want(LAST - 2_499, LAST) and stored_rows(db) == 2_500


@pytest.mark.parametrize("landed", [False, True], ids=["rolled back", "committed, acknowledgement lost"])
def test_an_unknown_commit_is_never_retried_and_the_next_pass_reads_storage(db, monkeypatch, landed):
    real, calls = bf.store_batch_fenced, []

    def unknown(*args, **kwargs):
        calls.append(1)
        if landed:
            real(*args, **kwargs)
        raise CommitOutcomeUnknown("acknowledgement lost")

    monkeypatch.setattr(bf, "store_batch_fenced", unknown)
    report, _ = go(db, [*START, START[0]])
    assert calls == [1] and report.final_state.phase is Phase.STOPPED and not report.reached_live
    assert report.terminal_reason.startswith("COMMIT_OUTCOME_UNKNOWN")
    assert stored_slots(db) == (want(LAST - 49, LAST) if landed else set())  # decided by storage, not by the error
    monkeypatch.setattr(bf, "store_batch_fenced", real)
    fake = Fake()
    again, _ = go(db, START, fake=fake)
    assert again.reached_live and stored_rows(db) == 50
    assert again.backfills[0].verified_repaired == (0 if landed else 50) and len(fake.klines) == (0 if landed else 1)


def test_live_covers_only_the_recovery_window_and_older_history_stays_visibly_missing(db):
    report, _ = go(db, START)
    assert report.reached_live and report.verified.start_ms == slot(LAST - 49)
    assert stored_slots(db) == want(LAST - 49, LAST) and slot(LAST - 50) not in stored_slots(db)  # nothing invented


def test_a_slot_the_exchange_lacks_stays_missing_and_is_never_filled(db):
    report, _ = go(db, START, fake=Fake(lambda t: t != slot(LAST - 10)))
    assert not report.reached_live and report.final_state.verified is None
    assert slot(LAST - 10) not in stored_slots(db) and stored_rows(db) == 49


def test_a_restriction_during_a_multi_page_recovery_stops_later_pages(db):
    fake = Fake()
    fake.override = lambda n, q, tf: (test_backfill.ok([test_backfill.kline_row(t, tf) for t in range(
        int(q["startTime"]), int(q["endTime"]) + 1, tf.duration_ms)]) if n == 1 else
        test_backfill.status(429, headers={"Retry-After": "30"}))
    report, _ = go(db, START, fake=fake, window=2_500)
    assert report.final_state.phase is Phase.RESTRICTED and report.restriction == "RATE_LIMITED"
    assert len(fake.klines) == 2 and stored_slots(db) == want(LAST - 2_499, LAST - 1_500)


# --- real PostgreSQL only ---

def test_an_expired_lease_cannot_start_a_recovery(engine):
    lease = take(engine)
    expire(engine)
    fake = Fake()
    report, _ = go(engine, START, fake=fake, lease=lease)
    assert fake.requests == [] and report.terminal_reason == "LEASE_LOST" and stored_rows(engine) == 0


def test_the_old_holder_cannot_report_recovery_after_a_takeover_and_the_new_one_can(engine):
    old = take(engine)
    expire(engine)
    new = take(engine, "holder-b")
    fake = Fake()
    stale, _ = go(engine, START, fake=fake, lease=old)
    assert fake.requests == [] and stale.terminal_reason == "LEASE_LOST" and not stale.reached_live
    fresh, _ = go(engine, START, lease=new)
    assert fresh.reached_live and stored_slots(engine) == want(LAST - 49, LAST) and stored_rows(engine) == 50
