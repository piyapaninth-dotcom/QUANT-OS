"""A bounded, caller-driven, OFFLINE pass that joins scripted stream events to the REST backfill (M2-C7d).

The stream is a doorbell. This is the only place that turns the pure state machine's `RunBackfill` action into a call to
`run_backfill`, which stays the ONLY candle writer: nothing here stores a candle, opens a connection, sleeps, reads the
local clock or retries. `Wait`, `Connect` and `Subscribe` actions are only recorded; the script supplies the matching
`Connected`/`Subscribed` events itself.

TRUSTED TIME. `trusted()` is supplied by the caller and returns a `TrustedNow` or a `ClockRefusal`. The range is derived
from `effective_ms - MAX_ROUND_TRIP_MS`, an instant slightly EARLIER than the trusted one, because the executor judges
closure with the exchange time it measures itself. Event times and closed flags never choose a range, so a future-dated
notice cannot widen it. A refused clock, or an end the executor still refuses as not closed, is a CLOCK refusal: the
range is not shrunk and not retried with older times here.

EVIDENCE. A `BackfillResult` is built only from a real `BackfillOutcome`: status COMPLETE, the exact window, a storage
re-read (`remaining_missing` is not None), zero missing, zero deferred and a trusted instant (`clock_history`). Anything
else reaches the machine as a failure. `clock_history.effective_ms` is a trusted instant taken during the pass, not
proof of the re-read; the re-read is proven by `remaining_missing`. `LeaseLost` and `CommitOutcomeUnknown` stop the
pass at once and nothing is retried after an unknown commit.
"""
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass

from sqlalchemy import Engine

from tradeplat.market_data.backfill import ALLOWED_SYMBOLS, BackfillOutcome, BackfillStatus, Replies, run_backfill
from tradeplat.market_data.backfill_plan import InvalidBackfillInput
from tradeplat.market_data.closure import MAX_ROUND_TRIP_MS
from tradeplat.market_data.lease import CommitOutcomeUnknown, Lease, LeaseLost
from tradeplat.market_data.stream_messages import NoticeError, parse_kline_notice
from tradeplat.market_data.stream_recovery import (
    Action,
    BackfillResult,
    ClockRefused,
    Event,
    Notice,
    Phase,
    ProviderRestricted,
    RecoveryConfig,
    RunBackfill,
    State,
    Verified,
    initial_state,
    step,
    target_range,
)
from tradeplat.market_data.stream_recovery import CommitOutcomeUnknown as UnknownCommitEvent
from tradeplat.market_data.stream_recovery import LeaseLost as LeaseLostEvent
from tradeplat.market_data.trusted_clock import ClockRefusal, TrustedNow

ScriptItem = Event | str | bytes
HARD_MAX_BACKFILLS = 16


@dataclass(frozen=True)
class BackfillRecord:
    request_id: int
    window: tuple[int, int] | None
    status: str  # a BackfillStatus value, or CLOCK_REFUSED when no executor result exists
    verified_repaired: int | None  # from the executor's storage re-read
    remaining_missing: int | None
    deferred_slots: int
    reported_verified: bool  # the machine was told this result proves the window complete


@dataclass(frozen=True)
class PassReport:
    initial_state: State
    final_state: State
    events: tuple[Event, ...]  # every event the machine processed, results included
    phases: tuple[Phase, ...]  # the phase after each of those events
    actions: tuple[Action, ...]
    backfills: tuple[BackfillRecord, ...]
    refused_messages: tuple[str, ...]  # raw messages that were not valid notices; they changed nothing
    clock_refusals: int
    restriction: str | None
    terminal_reason: str | None
    reached_live: bool
    verified: Verified | None  # the window verified last; the history before it is not claimed
    incomplete: str | None  # why the pass ended with a request still outstanding


def backfill_result(request_id: int, window: tuple[int, int], chosen_at_ms: int, out: BackfillOutcome,
            series: tuple[object, str, object]) -> tuple[BackfillResult, bool]:
    proven = (out.status is BackfillStatus.COMPLETE and out.target == window and out.series == series
              and out.remaining_missing == 0 and out.deferred_slots == 0 and out.clock_history is not None)
    verified_at = out.clock_history.effective_ms if out.clock_history is not None else chosen_at_ms
    failure = None if proven else ("UNVERIFIED" if out.status is BackfillStatus.COMPLETE else out.status.value)
    return (BackfillResult(request_id, window[0], window[1], chosen_at_ms, verified_at,
                           out.remaining_missing is not None, out.remaining_missing, out.deferred_slots, failure),
            proven)


def run_script(
    engine: Engine, lease: Lease, replies: Replies, config: RecoveryConfig, script: Sequence[ScriptItem], *,
    local_ms: Callable[[], int], trusted: Callable[[], TrustedNow | ClockRefusal],
    previous: TrustedNow | None = None, max_backfills: int = 8,
    arrivals: Mapping[int, Sequence[ScriptItem]] | None = None,
) -> PassReport:
    if config.symbol not in ALLOWED_SYMBOLS:
        raise InvalidBackfillInput(f"{config.symbol!r} is not an allowed series")
    if type(max_backfills) is not int or not 1 <= max_backfills <= HARD_MAX_BACKFILLS:
        raise ValueError(f"max_backfills must be a whole number from 1 to {HARD_MAX_BACKFILLS}")
    series = (config.exchange, config.symbol, config.timeframe)
    first = state = initial_state(config)
    events: list[Event] = []
    phases: list[Phase] = []
    actions: list[Action] = []
    records: list[BackfillRecord] = []
    refused: list[str] = []
    clock_refusals = backfills = 0
    live = False
    history = previous
    incomplete: str | None = None

    def feed(event: Event) -> RunBackfill | None:
        nonlocal state, live
        state, emitted = step(config, state, event)
        events.append(event)
        phases.append(state.phase)
        actions.extend(emitted)
        live = live or state.phase is Phase.LIVE
        return next((a for a in emitted if isinstance(a, RunBackfill)), None)

    def record(request_id: int, window: tuple[int, int] | None, out: BackfillOutcome | None,
               reported: bool, label: str = "CLOCK_REFUSED") -> None:
        records.append(BackfillRecord(
            request_id, window, label if out is None else out.status.value,
            out.verified_repaired if out else None, out.remaining_missing if out else None,
            out.deferred_slots if out else 0, reported))

    def convert(item: ScriptItem) -> Event | None:
        if isinstance(item, BackfillResult | ClockRefused):
            raise ValueError("results come only from the executor, never from the script")
        if not isinstance(item, str | bytes):
            return item
        try:
            return Notice(parse_kline_notice(item, exchange=config.exchange, symbol=config.symbol,
                                             timeframe=config.timeframe))
        except NoticeError as exc:
            refused.append(str(exc))
            return None

    for item in script:
        scripted = convert(item)
        if scripted is None:
            continue
        request = feed(scripted)
        for _ in range(max_backfills + 1):  # a bounded chain: each result may ask for the next request
            if request is None:
                break
            if backfills == max_backfills:
                incomplete = "BACKFILL_BUDGET_EXHAUSTED"
                break
            backfills += 1
            now = trusted()
            if isinstance(now, ClockRefusal):
                clock_refusals += 1
                record(request.request_id, None, None, False)
                request = feed(ClockRefused(request.request_id))
                continue
            chosen = now.effective_ms - MAX_ROUND_TRIP_MS
            window = target_range(config, chosen)
            if window is None:
                incomplete = "NO_CLOSED_RANGE"
                break
            event: Event
            out: BackfillOutcome | None = None
            reported = False
            label = "CLOCK_REFUSED"
            try:
                out = run_backfill(engine, lease, replies, series, target_start_ms=window[0], target_end_ms=window[1],
                                   local_ms=local_ms, previous=history, max_requests=config.max_requests)
            except InvalidBackfillInput:
                event = ClockRefused(request.request_id)  # not closed for the executor: the window is never shrunk
            except LeaseLost:
                event, label = LeaseLostEvent(), "LEASE_LOST"
            except CommitOutcomeUnknown:
                event, label = UnknownCommitEvent(), "COMMIT_OUTCOME_UNKNOWN"  # never retried: re-read storage
            else:
                history = out.clock_history or history
                if out.status is BackfillStatus.PROVIDER_RESTRICTED:
                    event = ProviderRestricted(out.provider_restriction or "UNKNOWN")
                elif out.status is BackfillStatus.CLOCK_REFUSED:
                    event = ClockRefused(request.request_id)
                else:
                    event, reported = backfill_result(request.request_id, window, chosen, out, series)
            clock_refusals += isinstance(event, ClockRefused)
            record(request.request_id, window, out, reported, label)
            for late in (arrivals or {}).get(request.request_id, ()):  # delivered while it was outstanding
                if (arrived := convert(late)) is not None:
                    feed(arrived)
            request = feed(event)
        if incomplete is not None:
            break
    return PassReport(first, state, tuple(events), tuple(phases), tuple(actions), tuple(records), tuple(refused),
                      clock_refusals, state.reason if state.phase is Phase.RESTRICTED else None,
                      state.reason if state.phase is Phase.STOPPED else None, live, state.verified, incomplete)
