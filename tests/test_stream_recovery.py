"""M2-C7: the pure recovery state machine. Events are scripted; nothing connects, stores or reads a clock."""
import ast
import dataclasses
from pathlib import Path

import pytest

from tradeplat.core.timeframes import Timeframe
from tradeplat.market_data.models import Exchange
from tradeplat.market_data.stream_messages import KlineNotice
from tradeplat.market_data.stream_recovery import (
    BackfillResult,
    ClockRefused,
    CommitOutcomeUnknown,
    Connect,
    Connected,
    Disconnected,
    InvalidRecoveryConfig,
    InvalidTransition,
    LeaseLost,
    Notice,
    Phase,
    ProviderRestricted,
    RecoveryConfig,
    ReportGap,
    ReportRestriction,
    RestrictionCleared,
    RunBackfill,
    Start,
    Stop,
    StopRuntime,
    Subscribe,
    Subscribed,
    Wait,
    initial_state,
    step,
    target_range,
)

M = 60_000
T0 = 29_000_000 * M  # a minute boundary
SETTLE = 2_000
ROOT = Path(__file__).resolve().parents[1]


def make(**over):
    values = {"exchange": Exchange.BINANCE, "symbol": "BTCUSDT", "timeframe": Timeframe.M1, "history_start_ms": 0,
              "window_slots": 100, "max_requests": 4, "reconnect_budget": 3, "recovery_attempts": 3,
              "backoff_ms": (1_000, 5_000), "settle_ms": SETTLE}
    return RecoveryConfig(**{**values, **over})


CONFIG = make()


def notice(opened, closed=True, **over):
    fields = {"exchange": Exchange.BINANCE, "symbol": "BTCUSDT", "timeframe": Timeframe.M1, "open_time_ms": opened,
              "close_time_ms": opened + M - 1, "event_time_ms": opened + M, "closed": closed}
    return Notice(KlineNotice(**{**fields, **over}))


def done(state, now=T0 + SETTLE, **over):
    """A complete, verified result for the outstanding request, chosen at trusted instant `now`."""
    start, end = target_range(CONFIG, now)
    fields = {"request_id": state.in_flight, "start_ms": start, "end_ms": end, "chosen_at_ms": now,
              "verified_at_ms": now + 10, "storage_reread": True, "remaining_missing": 0, "deferred_slots": 0}
    return BackfillResult(**{**fields, **over})


def run(*events, state=None):
    state = state or initial_state(CONFIG)
    actions = ()
    for event in events:
        state, actions = step(CONFIG, state, event(state) if callable(event) else event)
    return state, actions


def syncing():
    return run(Start(), Connected(), Subscribed())[0]


def live():
    return run(done, state=syncing())[0]


def kinds(actions):
    return [type(a) for a in actions]


# --- startup and completeness ---

def test_startup_connects_subscribes_and_reconciles_before_anything_else():
    state, actions = run(Start())
    assert state.phase is Phase.CONNECTING and kinds(actions) == [Connect]
    state, actions = run(Connected(), state=state)
    assert kinds(actions) == [Subscribe]
    state, actions = run(Subscribed(), state=state)
    assert state.phase is Phase.SYNCING and actions == (RunBackfill(1, CONFIG),)


def test_live_only_after_a_verified_complete_result_and_it_records_the_window():
    state = live()
    assert state.phase is Phase.LIVE
    assert (state.verified.start_ms, state.verified.end_ms) == (T0 - 100 * M, T0 - M)
    assert state.verified.verified_at_ms == T0 + SETTLE + 10


@pytest.mark.parametrize("over", [
    {"storage_reread": False}, {"remaining_missing": 1}, {"remaining_missing": None}, {"deferred_slots": 1},
    {"failure": "NO_DATA"}, {"failure": "DATABASE_FAILED"}, {"end_ms": T0 - 2 * M}, {"start_ms": T0 - 5 * M},
    {"verified_at_ms": T0},
], ids=repr)
def test_anything_short_of_proof_is_not_live(over):
    state, actions = run(lambda s: done(s, **over), state=syncing())
    assert state.phase is Phase.SYNCING and state.verified is None
    assert kinds(actions) == [ReportGap, Wait, RunBackfill]


def test_a_stale_or_repeated_result_changes_nothing():
    state = syncing()
    assert run(lambda s: done(s, request_id=99), state=state) == (state, ())
    after = live()
    assert run(BackfillResult(1, 0, 0, 0, 0, True, 0, 0), state=after) == (after, ())


def test_failed_reconciliations_are_bounded_and_reported():
    state, partial = syncing(), lambda s: done(s, remaining_missing=5)
    state, _ = run(partial, partial, state=state)
    state, actions = run(partial, state=state)
    assert state.phase is Phase.SYNCING and state.in_flight is None and kinds(actions) == [ReportGap]
    state, actions = run(notice(T0), state=state)  # the next closed candle starts a new bounded round
    assert state.failures == 0 and kinds(actions) == [Wait, RunBackfill]


def test_clock_refusal_stays_not_live_without_any_local_time():
    state, actions = run(lambda s: ClockRefused(s.in_flight), state=syncing())
    assert state.phase is Phase.SYNCING and kinds(actions) == [ReportGap, Wait, RunBackfill]
    assert actions[0].reason == "CLOCK_REFUSED" and actions[1].delay_ms >= SETTLE


# --- notices ---

def test_a_closed_notice_leaves_live_and_waits_out_the_settle_margin():
    state, actions = run(notice(T0), state=live())
    assert state.phase is Phase.SYNCING and kinds(actions) == [Wait, RunBackfill] and actions[0].delay_ms == SETTLE


@pytest.mark.parametrize("event", [notice(T0, closed=False), notice(T0 - M), notice(T0 - 50 * M)],
                         ids=["forming", "already-verified", "old"])
def test_forming_repeated_and_old_notices_do_nothing(event):
    state = live()
    assert run(event, state=state) == (state, ())


def test_duplicates_are_coalesced_and_the_watermark_never_moves_back():
    state, _ = run(notice(T0), state=live())
    assert run(notice(T0), state=state) == (state, ())
    assert run(notice(T0 - M), state=state) == (state, ())
    later, actions = run(notice(T0 + M), state=state)
    assert later.newest_closed_ms == T0 + M and actions == ()  # no overlapping backfill


def test_a_notice_during_a_backfill_forces_a_second_one_before_live():
    state = syncing()
    state, actions = run(notice(T0), state=state)  # arrives while A (ending T0 - M) runs
    assert actions == ()
    state, actions = run(done, state=state)  # A is complete for ITS range
    assert state.phase is Phase.SYNCING and kinds(actions) == [ReportGap, Wait, RunBackfill]
    state, actions = run(lambda s: done(s, now=T0 + M + SETTLE), state=state)  # B covers T0
    assert state.phase is Phase.LIVE and actions == () and state.verified.end_ms == T0


def test_a_candle_that_never_becomes_covered_never_gives_live():
    state, _ = run(notice(T0 + 10_000 * M), state=syncing())
    state, _ = run(done, done, done, state=state)
    assert state.phase is Phase.SYNCING and state.in_flight is None


def test_a_notice_for_another_series_is_a_caller_bug():
    with pytest.raises(InvalidTransition):
        run(notice(T0, symbol="ETHUSDT"), state=live())


# --- disconnect, restriction, stop ---

def test_disconnect_leaves_live_backs_off_and_reconciles_again():
    state, actions = run(Disconnected(), state=live())
    assert state.phase is Phase.CONNECTING and actions == (Wait(1_000), Connect())
    state, actions = run(Connected(), Subscribed(), state=state)
    assert state.phase is Phase.SYNCING and kinds(actions) == [RunBackfill]


def test_a_backfill_that_predates_a_reconnect_never_gives_live_and_never_overlaps():
    state = syncing()
    old = state.in_flight
    state, actions = run(Disconnected(), Connected(), Subscribed(), state=state)
    assert actions == () and state.in_flight == old and state.rerun
    state, actions = run(done, state=state)
    assert state.phase is Phase.SYNCING and actions == (RunBackfill(old + 1, CONFIG),)
    assert run(done, state=state)[0].phase is Phase.LIVE


def test_a_result_arriving_while_disconnected_is_not_live():
    state, _ = run(Disconnected(), state=syncing())
    state, actions = run(done, state=state)
    assert state.phase is Phase.CONNECTING and actions == () and state.in_flight is None


def test_reconnects_are_bounded_until_a_verified_result():
    state, actions = run(Disconnected(), Disconnected(), Disconnected(), state=live())
    assert actions == (Wait(5_000), Connect())
    state, actions = run(Disconnected(), state=state)
    assert state.phase is Phase.STOPPED and actions == (StopRuntime("RECONNECT_BUDGET_EXHAUSTED"),)


def test_a_connection_that_flaps_without_ever_verifying_gives_up():
    state = syncing()
    flap = (Disconnected(), Connected(), Subscribed())
    state, _ = run(*flap, *flap, *flap, state=state)
    assert state.phase is Phase.SYNCING and state.reconnects == 3
    assert run(Disconnected(), state=state)[0].phase is Phase.STOPPED


@pytest.mark.parametrize("kind", ["429", "418", "451", "GATE_UNAVAILABLE"])
def test_a_restriction_is_sticky_until_explicitly_cleared(kind):
    state, actions = run(ProviderRestricted(kind), state=syncing())
    assert state.phase is Phase.RESTRICTED and actions == (ReportRestriction(kind),)
    for event in (Disconnected(), notice(T0)):
        state, actions = run(event, state=state)
        assert state.phase is Phase.RESTRICTED and actions == ()
    for event in (Start(), Connected(), Subscribed()):
        with pytest.raises(InvalidTransition):
            run(event, state=state)
    with pytest.raises(InvalidTransition):
        run(RestrictionCleared("  "), state=state)
    state, actions = run(RestrictionCleared("operator-1"), state=state)
    assert state.phase is Phase.DISCONNECTED and actions == ()


@pytest.mark.parametrize("event", [LeaseLost(), CommitOutcomeUnknown(), Stop()], ids=lambda e: type(e).__name__)
def test_stopping_is_terminal(event):
    state, actions = run(event, state=live())
    assert state.phase is Phase.STOPPED and kinds(actions) == [StopRuntime]
    for later in (Start(), Connected(), Subscribed(), Disconnected(), notice(T0 + M), Stop()):
        assert run(later, state=state) == (state, ())


@pytest.mark.parametrize(("state", "event"), [
    (initial_state(CONFIG), Connected()), (initial_state(CONFIG), Subscribed()), (live(), Start()),
    (live(), Subscribed()), (run(Start())[0], Subscribed()), (live(), RestrictionCleared("x")), (live(), object()),
], ids=lambda v: type(v).__name__)
def test_impossible_reports_are_refused(state, event):
    with pytest.raises(InvalidTransition):
        step(CONFIG, state, event)


def test_a_state_cannot_be_used_with_another_configuration():
    with pytest.raises(InvalidTransition):
        step(make(window_slots=101), live(), Stop())


# --- configuration ---

@pytest.mark.parametrize("over", [
    {"exchange": Exchange.BYBIT}, {"symbol": "btc"}, {"timeframe": "1m"}, {"history_start_ms": 1},
    {"history_start_ms": -M}, {"window_slots": 0}, {"window_slots": 4_001}, {"window_slots": True},
    {"max_requests": 17}, {"reconnect_budget": 0}, {"reconnect_budget": 101}, {"recovery_attempts": 0},
    {"backoff_ms": ()}, {"backoff_ms": [1]}, {"backoff_ms": (-1,)}, {"backoff_ms": (float("nan"),)},
    {"settle_ms": 1_999}, {"settle_ms": float("inf")},
], ids=repr)
def test_invalid_configuration(over):
    with pytest.raises(InvalidRecoveryConfig):
        make(**over)


def test_there_are_no_defaults_and_the_hash_is_deterministic():
    assert all(f.default is dataclasses.MISSING for f in dataclasses.fields(RecoveryConfig))
    assert make().config_hash == CONFIG.config_hash != make(settle_ms=3_000).config_hash


def test_the_target_range_is_closed_bounded_and_clipped_to_history():
    assert target_range(CONFIG, T0 + SETTLE - 1) == (T0 - 101 * M, T0 - 2 * M)
    assert target_range(CONFIG, T0 + SETTLE) == (T0 - 100 * M, T0 - M)
    assert target_range(make(history_start_ms=T0 - 3 * M), T0 + SETTLE) == (T0 - 3 * M, T0 - M)
    assert target_range(make(history_start_ms=T0), T0 + SETTLE) is None


# --- determinism and purity ---

SCRIPT = [Start(), Connected(), Subscribed(), notice(T0), done, Disconnected(), Connected(), Subscribed(), done]


def replay(events):
    state, trail = initial_state(CONFIG), []
    for event in events:
        state, actions = step(CONFIG, state, event(state) if callable(event) else event)
        trail.append((state, actions))
    return trail


def test_determinism_and_prefix_invariance():
    full = replay(SCRIPT)
    assert full == replay(SCRIPT)
    for n in range(len(SCRIPT)):
        assert replay(SCRIPT[:n]) == full[:n]


def test_states_are_immutable_and_hold_no_growing_history():
    state = live()
    with pytest.raises(dataclasses.FrozenInstanceError):
        state.phase = Phase.STOPPED
    for i in range(500):
        state, _ = run(notice(T0 + i * M), state=state)
    assert not any(isinstance(v, list | tuple | dict | set) for v in vars(state).values())


@pytest.mark.parametrize("name", ["stream_messages.py", "stream_recovery.py"])
def test_the_modules_import_nothing_that_can_act(name):
    source = (ROOT / "tradeplat" / "market_data" / name).read_text(encoding="utf-8")
    modules = {a.name for n in ast.walk(ast.parse(source)) if isinstance(n, ast.Import) for a in n.names}
    modules |= {n.module for n in ast.walk(ast.parse(source)) if isinstance(n, ast.ImportFrom)}
    standard = {"hashlib", "json", "re", "dataclasses", "enum", "typing"}
    internal = {"tradeplat.core.timeframes", "tradeplat.market_data.models", "tradeplat.market_data.closure",
                "tradeplat.market_data.backfill_plan", "tradeplat.market_data.stream_messages"}
    assert modules <= standard | internal
    for word in (".now(", "utcnow", "time.time", "monotonic", "Candle(", "store_", "Session"):
        assert word not in source, word
