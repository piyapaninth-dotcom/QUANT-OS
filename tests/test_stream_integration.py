"""M2-C7d: scripted stream events joined to the REST backfill. The exchange is a fake reply function: no network.

Tests using `db` run on the SQLite stand-in (logic only) and on real PostgreSQL in CI.
"""
import ast
import json

import pytest

from tests import test_backfill, test_lease, test_sync_writers
from tests.binance_helpers import status
from tests.test_backfill import BASE, H1, Fake, S, slot, stored_slots, want
from tests.test_ingestion_cycle import Clock, take_over
from tests.test_lease import take
from tradeplat.core.config import ROOT
from tradeplat.core.timeframes import Timeframe
from tradeplat.market_data import backfill as bf
from tradeplat.market_data.backfill import BackfillOutcome, BackfillStatus
from tradeplat.market_data.backfill_plan import InvalidBackfillInput
from tradeplat.market_data.models import Exchange
from tradeplat.market_data.stream_integration import backfill_result, run_script
from tradeplat.market_data.stream_recovery import (
    BackfillResult,
    Connected,
    Disconnected,
    InvalidTransition,
    Phase,
    RecoveryConfig,
    Start,
    Subscribed,
)
from tradeplat.market_data.trusted_clock import ClockRefusal, TrustedNow

db = test_sync_writers.db
engine, quick = test_lease.engine, test_lease.quick
sqlite_engine, stand_in = test_lease.sqlite_engine, test_lease.stand_in

H = H1.duration_ms
START = [Start(), Connected(), Subscribed()]
LAST = 2_999  # the newest closed H1 slot at S: its candle closed at BASE


def raw(opened, closed=True, tf=H1, symbol="BTCUSDT"):
    return json.dumps({"e": "kline", "E": opened + tf.duration_ms, "s": symbol, "k": {
        "t": opened, "T": opened + tf.duration_ms - 1, "s": symbol, "i": tf.value, "x": closed}})


def go(db_, script, *, fake=None, times=(S,), tf=H1, symbol="BTCUSDT", window=50, clock=None, trusted=None,
       ahead=0, lease=None, **kw):
    """Run a pass. `times` are the trusted instants returned by successive trusted() calls (the last repeats)."""
    fake = fake or Fake()
    clock = clock or Clock(S)
    config = RecoveryConfig(exchange=Exchange.BINANCE, symbol=symbol, timeframe=tf, history_start_ms=slot(0, tf),
                            window_slots=window, max_requests=4, reconnect_budget=3, recovery_attempts=3,
                            backoff_ms=(1_000,), settle_ms=2_000)
    queue = list(times)

    def moving():
        t = queue.pop(0) if len(queue) > 1 else queue[0]
        fake.server, clock.now = t, t  # the fake exchange and the local clock follow the trusted instant
        return TrustedNow(t + ahead, t + ahead, t + ahead, False)

    report = run_script(db_, lease or test_backfill.holder(db_), lambda r: fake(r), config, script, local_ms=clock,
                        trusted=trusted or moving, **kw)
    return report, fake


# --- normal operation ---

def test_start_reconciles_through_the_backfill_and_only_then_is_live(db):
    report, fake = go(db, START)
    assert report.reached_live and report.final_state.phase is Phase.LIVE and report.incomplete is None
    assert report.phases == (Phase.CONNECTING, Phase.CONNECTING, Phase.SYNCING, Phase.LIVE)
    (record,) = report.backfills
    assert (record.status, record.verified_repaired, record.remaining_missing, record.deferred_slots,
            record.reported_verified) == ("COMPLETE", 50, 0, 0, True)
    assert record.window == (slot(LAST - 49), slot(LAST)) == (report.verified.start_ms, report.verified.end_ms)
    assert stored_slots(db) == want(LAST - 49, LAST) and len(fake.klines) == 1


@pytest.mark.parametrize("symbol", ["BTCUSDT", "ETHUSDT"])
@pytest.mark.parametrize("tf", list(Timeframe), ids=str)
def test_every_timeframe_and_symbol(db, symbol, tf):
    last = LAST if tf is H1 else 99
    report, _ = go(db, START, tf=tf, symbol=symbol, window=5)
    assert report.reached_live and report.verified.end_ms == slot(last, tf) == BASE - tf.duration_ms
    assert stored_slots(db, symbol, tf.value) == want(last - 4, last, tf)


def test_a_notice_cannot_arrive_before_the_start_and_nothing_is_stored(db):
    report, fake = go(db, [raw(BASE, closed=False), raw(BASE)])
    assert fake.requests == [] and stored_slots(db) == set() and report.backfills == ()
    assert report.final_state.newest_closed_ms == BASE and report.final_state.phase is Phase.DISCONNECTED


# --- the critical scenario ---

def test_a_newer_closed_notice_during_a_backfill_forces_a_second_one_before_live(db):
    later = BASE + H + 4_000  # trusted time at which slot 3000 is closed even for the stricter executor
    report, fake = go(db, START, times=(S, later), arrivals={1: [raw(BASE)]})
    a, b = report.backfills
    assert a.window[1] == slot(LAST) and a.reported_verified  # A really was complete for ITS range
    assert b.window[1] == slot(LAST + 1) and b.reported_verified
    assert Phase.LIVE not in report.phases[:-1] and report.phases[-1] is Phase.LIVE
    assert report.phases[3:5] == (Phase.SYNCING, Phase.SYNCING)  # after the notice and after A's result
    assert stored_slots(db) == want(LAST - 49, LAST + 1)
    assert [(int(k["startTime"]), int(k["endTime"])) for k in fake.klines] == [
        (slot(LAST - 49), slot(LAST)), (slot(LAST + 1), slot(LAST + 1))]


@pytest.mark.parametrize("opened", [BASE, slot(13_000)], ids=["before-settle", "far-future"])
def test_a_notice_never_widens_the_range_and_never_gives_live(db, opened):
    report, fake = go(db, [*START, raw(opened)])
    assert report.phases[3] is Phase.LIVE and report.phases[-1] is Phase.SYNCING
    assert len(report.backfills) == 4 and {r.window[1] for r in report.backfills} == {slot(LAST)}
    assert max(int(k["endTime"]) for k in fake.klines) <= slot(LAST) and len(fake.klines) == 1
    assert stored_slots(db) == want(LAST - 49, LAST)


def test_forming_old_duplicate_and_invalid_messages_start_no_backfill(db):
    junk = ["{", b"\xff", raw(BASE, tf=Timeframe.M5), raw(BASE, symbol="ETHUSDT")]
    report, fake = go(db, [*START, raw(BASE, closed=False), raw(slot(LAST)), raw(slot(LAST)), raw(slot(2_000)), *junk])
    assert len(report.backfills) == 1 and report.final_state.phase is Phase.LIVE and len(fake.klines) == 1
    assert len(report.refused_messages) == 4


def test_a_duplicate_closed_notice_does_not_repeat_the_backfill(db):
    report, _ = go(db, [*START, raw(BASE), raw(BASE)], times=(S, BASE + H + 4_000))
    assert len(report.backfills) == 2 and report.final_state.phase is Phase.LIVE


def test_the_range_is_chosen_from_an_instant_earlier_than_the_trusted_one(db):
    """At this instant the machine alone would include slot 3000, which the executor does not yet consider closed."""
    report, fake = go(db, START, times=(BASE + H + 2_500,))
    assert report.reached_live and report.verified.end_ms == slot(LAST) and report.clock_refusals == 0


# --- incomplete evidence ---

NOW = TrustedNow(S, S, S, False)
WINDOW = (slot(0), slot(9))


def outcome(**over):
    fields = {"status": BackfillStatus.COMPLETE, "series": (Exchange.BINANCE, "BTCUSDT", H1), "target": WINDOW,
              "plan": None, "pages": (), "initial_missing": 10, "remaining_missing": 0, "verified_repaired": 10,
              "deferred_slots": 0, "inserted": 10, "already_stored": 0, "conflicts": 0, "rejected": 0,
              "clock_history": NOW}
    return BackfillOutcome(**{**fields, **over})


def test_a_result_is_verified_only_when_every_piece_of_evidence_is_present():
    series = (Exchange.BINANCE, "BTCUSDT", H1)
    result, proven = backfill_result(1, WINDOW, S - 2_000, outcome(), series)
    assert proven and result.failure is None and result.storage_reread and result.verified_at_ms == S
    for over, failure in [({"remaining_missing": None}, "UNVERIFIED"), ({"remaining_missing": 1}, "UNVERIFIED"),
                          ({"deferred_slots": 1}, "UNVERIFIED"), ({"clock_history": None}, "UNVERIFIED"),
                          ({"target": (slot(0), slot(8))}, "UNVERIFIED"),
                          ({"series": (Exchange.BINANCE, "ETHUSDT", H1)}, "UNVERIFIED"),
                          ({"status": BackfillStatus.PARTIAL}, "PARTIAL"),
                          ({"status": BackfillStatus.NO_DATA}, "NO_DATA"),
                          ({"status": BackfillStatus.DATABASE_FAILED}, "DATABASE_FAILED")]:
        result, proven = backfill_result(1, WINDOW, S - 2_000, outcome(**over), series)
        assert not proven and result.failure == failure, over
    assert backfill_result(1, WINDOW, S, outcome(remaining_missing=None), series)[0].storage_reread is False

def test_a_partial_backfill_is_never_live_and_storage_decides_the_counts(db):
    report, _ = go(db, START, fake=Fake(lambda t: t not in want(2_960, 2_964)))
    assert not report.reached_live and report.final_state.phase is Phase.SYNCING and report.verified is None
    assert [(r.status, r.remaining_missing, r.verified_repaired, r.reported_verified) for r in report.backfills] == [
        ("PARTIAL", 5, 45, False), ("NO_DATA", 5, 0, False), ("NO_DATA", 5, 0, False)]  # retries ask for the 5 left
    assert stored_slots(db) == want(2_950, 2_999) - want(2_960, 2_964)


def test_an_empty_provider_reply_is_not_live_and_stores_nothing(db):
    report, _ = go(db, START, fake=Fake(lambda t: False))
    assert not report.reached_live and {r.status for r in report.backfills} == {"NO_DATA"}
    assert stored_slots(db) == set()


def test_a_restart_rederives_the_missing_slots_from_storage(db):
    go(db, START, fake=Fake(lambda t: t not in want(2_960, 2_964)))
    fake = Fake()
    report, _ = go(db, START, fake=fake)
    assert report.reached_live and report.backfills[0].verified_repaired == 5
    assert [(int(k["startTime"]), int(k["endTime"])) for k in fake.klines] == [(slot(2_960), slot(2_964))]


def test_a_budget_of_backfills_ends_the_pass_with_a_visible_reason(db):
    report, _ = go(db, START, fake=Fake(lambda t: False), max_backfills=1)
    assert report.incomplete == "BACKFILL_BUDGET_EXHAUSTED" and len(report.backfills) == 1 and not report.reached_live


# --- restrictions, clock, lease ---

@pytest.mark.parametrize(("code", "kind"), [(429, "RATE_LIMITED"), (418, "BANNED"), (451, "GEO_RESTRICTED")])
def test_a_restriction_stops_everything_and_nothing_is_sent_afterwards(db, code, kind):
    fake = Fake()
    fake.override = lambda n, q, tf: status(code, headers={"Retry-After": "30"})
    report, _ = go(db, [*START, raw(BASE), Disconnected()], fake=fake)
    assert report.final_state.phase is Phase.RESTRICTED and report.restriction == kind and not report.reached_live
    assert [r.status for r in report.backfills] == ["PROVIDER_RESTRICTED"] and len(fake.klines) == 1
    assert stored_slots(db) == set()


def test_a_refused_trusted_clock_calls_nothing_and_never_falls_back_to_local_time(db):
    script = [*START, raw(BASE)]
    report, fake = go(db, script, trusted=lambda: ClockRefusal.NO_OFFSET)
    assert fake.requests == [] and report.clock_refusals == 6 and not report.reached_live  # the notice restarts a round
    assert {(r.status, r.window) for r in report.backfills} == {("CLOCK_REFUSED", None)}
    again, _ = go(db, script, trusted=lambda: ClockRefusal.NO_OFFSET)
    assert again == report  # determinism
    for n in range(len(script) + 1):  # prefix invariance
        part, _ = go(db, script[:n], trusted=lambda: ClockRefusal.NO_OFFSET)
        assert report.events[:len(part.events)] == part.events and report.phases[:len(part.phases)] == part.phases


def test_a_clock_that_jumps_back_inside_the_executor_is_not_live_and_stores_nothing(db):
    report, _ = go(db, START, clock=Clock(S, shifts={4: -3_600_000}))
    assert not report.reached_live and report.backfills[0].status == "CLOCK_REFUSED" and stored_slots(db) == set()


def test_an_end_the_executor_does_not_consider_closed_is_a_clock_refusal_and_is_not_shrunk(db):
    report, fake = go(db, START, ahead=5 * H)
    assert fake.klines == [] and report.clock_refusals == 3 and not report.reached_live
    assert {r.window[1] for r in report.backfills} == {slot(LAST + 5)} and stored_slots(db) == set()


def test_a_lost_lease_stops_the_pass_and_sends_nothing(db):
    lease = take(db)
    take_over(db)
    fake = Fake()
    report, _ = go(db, [*START, raw(BASE), Disconnected()], fake=fake, lease=lease)
    assert fake.requests == [] and report.final_state.phase is Phase.STOPPED
    assert report.terminal_reason == "LEASE_LOST" and [r.status for r in report.backfills] == ["LEASE_LOST"]


def test_an_unknown_commit_stops_the_pass_and_is_never_retried(db, monkeypatch):
    calls = []

    def lost(*args, **kwargs):
        calls.append(1)
        raise test_backfill.CommitOutcomeUnknown("lost before the commit")

    monkeypatch.setattr(bf, "store_batch_fenced", lost)
    report, fake = go(db, [*START, raw(BASE), Disconnected()])
    assert calls == [1] and len(fake.klines) == 1 and report.final_state.phase is Phase.STOPPED
    assert report.terminal_reason.startswith("COMMIT_OUTCOME_UNKNOWN")
    assert [r.status for r in report.backfills] == ["COMMIT_OUTCOME_UNKNOWN"] and stored_slots(db) == set()


# --- invalid input ---

def test_results_cannot_be_scripted_and_impossible_events_are_refused(db):
    with pytest.raises(ValueError, match="executor"):
        go(db, [*START, BackfillResult(1, 0, 0, 0, 0, True, 0, 0)])
    with pytest.raises(InvalidTransition):
        go(db, [Connected()])


@pytest.mark.parametrize("budget", [0, 17, True, 1.5])
def test_the_backfill_budget_is_validated(db, budget):
    with pytest.raises(ValueError, match="max_backfills"):
        go(db, START, max_backfills=budget)


def test_only_the_two_allowed_symbols(db):
    with pytest.raises(InvalidBackfillInput):
        go(db, START, symbol="XRPUSDT")


# --- structure ---

MODULE = ROOT / "tradeplat" / "market_data" / "stream_integration.py"


def test_the_one_caller_of_the_executor_is_guarded_and_nothing_else_uses_it():
    others = [p for d in ("tradeplat", "scripts") for p in (ROOT / d).rglob("*.py") if p != MODULE]
    used = [p.name for p in others if "stream_integration" in p.read_text(encoding="utf-8")]
    assert others and used == ["live.py"]  # D-040: it borrows the result builder
    source = MODULE.read_text(encoding="utf-8")
    tree = ast.parse(source)
    assert not [n for n in ast.walk(tree) if isinstance(n, ast.While | ast.AsyncFunctionDef | ast.Await)]
    for word in ("HTTPTransport", "httpx", "acquire(", "release(", "store_batch_fenced", "Session", "sleep(",
                 "time.time", "datetime", "utcnow", "scheduler", "websocket", "Thread", "Candle("):
        assert word not in source, word
    modules = {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
    outside = {m for m in modules if not m.startswith("tradeplat.market_data.")}
    assert outside <= {"collections.abc", "dataclasses", "sqlalchemy"}
