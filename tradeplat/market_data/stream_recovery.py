"""The pure recovery state machine for a notification-only candle stream (M2-C7).

`step(config, state, event)` returns a new state and the actions a future runtime should carry out, in order. It does
nothing itself: no connection, request, database, clock or sleep. Candles are written only by the REST backfill.

LIVE means ONLY that the configured recovery window was verified complete in storage at the last reconciliation, and
that no closed-candle notice or reconnect is still waiting for one. It says nothing about older history, about a real
connection being healthy or about the provider. A lost notice is repaired by the next closed notice or reconnect.

RUN_BACKFILL contract: the runtime takes a trusted instant `chosen_at_ms`, runs the backfill over
`target_range(config, chosen_at_ms)`, re-reads storage and reports `BackfillResult`. At most one is ever outstanding.
A notice normally arrives before the settle margin, so a result that does not yet cover it is retried, not accepted.
"""
import hashlib
import json
import re
from dataclasses import asdict, dataclass, replace
from enum import StrEnum

from tradeplat.core.timeframes import Timeframe
from tradeplat.market_data.backfill_plan import HARD_MAX_REQUESTS, MAX_CANDLES_PER_REQUEST
from tradeplat.market_data.closure import DEFAULT_SETTLE_MS, latest_closed_open_ms
from tradeplat.market_data.models import SYMBOL_PATTERN, Exchange
from tradeplat.market_data.stream_messages import KlineNotice

CONFIG_VERSION = "stream-recovery-v1"
_MAX_BUDGET = 100
_MAX_DELAY_MS = 3_600_000


class InvalidRecoveryConfig(ValueError):
    pass


class InvalidTransition(ValueError):
    """The runtime reported something that cannot happen in this state: a bug in the caller, never ignored."""


def _bounded(value: object, name: str, low: int, high: int) -> None:
    if type(value) is not int or not low <= value <= high:
        raise InvalidRecoveryConfig(f"{name} must be a whole number from {low} to {high}")


@dataclass(frozen=True, kw_only=True)
class RecoveryConfig:
    """Every value is required: there are no production defaults."""
    exchange: Exchange
    symbol: str
    timeframe: Timeframe
    history_start_ms: int
    window_slots: int  # the maximum recovery window, in candles
    max_requests: int  # backfill pages per reconciliation
    reconnect_budget: int  # reconnects since the last LIVE before giving up
    recovery_attempts: int  # unsuccessful reconciliations in a row before waiting for the next trigger
    backoff_ms: tuple[int, ...]  # the last entry repeats
    settle_ms: int

    def __post_init__(self) -> None:
        if self.exchange is not Exchange.BINANCE or not isinstance(self.timeframe, Timeframe):
            raise InvalidRecoveryConfig("exchange must be Binance and timeframe a Timeframe")
        if not isinstance(self.symbol, str) or not re.fullmatch(SYMBOL_PATTERN, self.symbol):
            raise InvalidRecoveryConfig("invalid symbol")
        if type(self.history_start_ms) is not int or not self.timeframe.is_aligned(self.history_start_ms):
            raise InvalidRecoveryConfig("history_start_ms must be on the timeframe grid")
        _bounded(self.max_requests, "max_requests", 1, HARD_MAX_REQUESTS)
        _bounded(self.window_slots, "window_slots", 1, self.max_requests * MAX_CANDLES_PER_REQUEST)
        _bounded(self.reconnect_budget, "reconnect_budget", 1, _MAX_BUDGET)
        _bounded(self.recovery_attempts, "recovery_attempts", 1, _MAX_BUDGET)
        _bounded(self.settle_ms, "settle_ms", DEFAULT_SETTLE_MS, _MAX_DELAY_MS)  # never looser than storage
        if not isinstance(self.backoff_ms, tuple) or not 1 <= len(self.backoff_ms) <= _MAX_BUDGET:
            raise InvalidRecoveryConfig("backoff_ms must be a tuple of 1 to 100 delays")
        for delay in self.backoff_ms:
            _bounded(delay, "a backoff delay", 0, _MAX_DELAY_MS)

    @property
    def config_hash(self) -> str:
        text = json.dumps({"version": CONFIG_VERSION, **asdict(self)}, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(text.encode()).hexdigest()


def target_range(config: RecoveryConfig, trusted_ms: int) -> tuple[int, int] | None:
    """First and last candle open time to reconcile at a trusted instant, or None when nothing is closed yet."""
    end = latest_closed_open_ms(config.timeframe, trusted_ms, config.settle_ms)
    if end is None or end < config.history_start_ms:
        return None
    return max(config.history_start_ms, end - (config.window_slots - 1) * config.timeframe.duration_ms), end


class Phase(StrEnum):
    DISCONNECTED = "DISCONNECTED"
    CONNECTING = "CONNECTING"
    SYNCING = "SYNCING"
    LIVE = "LIVE"
    RESTRICTED = "RESTRICTED"
    STOPPED = "STOPPED"


@dataclass(frozen=True)
class Verified:
    start_ms: int
    end_ms: int
    verified_at_ms: int


@dataclass(frozen=True)
class State:
    config_hash: str
    phase: Phase = Phase.DISCONNECTED
    connected: bool = False
    in_flight: int | None = None  # the outstanding backfill request
    last_request_id: int = 0
    rerun: bool = False  # the outstanding backfill predates a reconnect: another one is needed after it
    newest_closed_ms: int | None = None  # newest candle a notice reported closed
    reconnects: int = 0
    failures: int = 0
    verified: Verified | None = None
    reason: str | None = None  # why it is RESTRICTED or STOPPED


def initial_state(config: RecoveryConfig) -> State:
    return State(config.config_hash)


# --- events (what the runtime reports) ---

@dataclass(frozen=True)
class Start:
    pass


@dataclass(frozen=True)
class Connected:
    pass


@dataclass(frozen=True)
class Subscribed:
    pass


@dataclass(frozen=True)
class Disconnected:  # also a failed connection or subscription attempt
    pass


@dataclass(frozen=True)
class Notice:
    notice: KlineNotice


@dataclass(frozen=True)
class BackfillResult:
    request_id: int
    start_ms: int
    end_ms: int
    chosen_at_ms: int  # trusted instant the range was derived from
    verified_at_ms: int  # trusted instant of the storage re-read
    storage_reread: bool
    remaining_missing: int | None
    deferred_slots: int
    failure: str | None = None


@dataclass(frozen=True)
class ClockRefused:
    request_id: int


@dataclass(frozen=True)
class ProviderRestricted:  # 429, 418, 451 or a gate refusal
    kind: str


@dataclass(frozen=True)
class RestrictionCleared:  # an explicit operator or gate decision, never a timer here
    reference: str


@dataclass(frozen=True)
class LeaseLost:
    pass


@dataclass(frozen=True)
class CommitOutcomeUnknown:
    pass


@dataclass(frozen=True)
class Stop:
    pass


Event = (Start | Connected | Subscribed | Disconnected | Notice | BackfillResult | ClockRefused | ProviderRestricted
         | RestrictionCleared | LeaseLost | CommitOutcomeUnknown | Stop)


# --- actions (what the runtime should do) ---

@dataclass(frozen=True)
class Connect:
    pass


@dataclass(frozen=True)
class Subscribe:
    pass


@dataclass(frozen=True)
class Wait:
    delay_ms: int


@dataclass(frozen=True)
class RunBackfill:
    request_id: int
    config: RecoveryConfig


@dataclass(frozen=True)
class ReportGap:
    reason: str
    newest_closed_ms: int | None
    verified: Verified | None


@dataclass(frozen=True)
class ReportRestriction:
    kind: str


@dataclass(frozen=True)
class StopRuntime:
    reason: str


Action = Connect | Subscribe | Wait | RunBackfill | ReportGap | ReportRestriction | StopRuntime
Result = tuple[State, tuple[Action, ...]]


def _backoff(config: RecoveryConfig, count: int) -> int:
    return config.backoff_ms[min(count, len(config.backoff_ms)) - 1]


def _backfill(config: RecoveryConfig, state: State, *before: Action) -> Result:
    request = state.last_request_id + 1
    return (replace(state, phase=Phase.SYNCING, in_flight=request, last_request_id=request, rerun=False),
            (*before, RunBackfill(request, config)))


def _retry(config: RecoveryConfig, state: State, reason: str) -> Result:
    """The reconciliation did not prove completeness: try again within the budget, otherwise report and wait."""
    failures = state.failures + 1
    state = replace(state, failures=failures, phase=Phase.SYNCING)
    gap = ReportGap(reason, state.newest_closed_ms, state.verified)
    if failures >= config.recovery_attempts:
        return state, (gap,)
    return _backfill(config, state, gap, Wait(max(_backoff(config, failures), config.settle_ms)))


def _stopped(state: State, reason: str) -> Result:
    return replace(state, phase=Phase.STOPPED, reason=reason, in_flight=None), (StopRuntime(reason),)


def step(config: RecoveryConfig, state: State, event: Event) -> Result:
    if state.config_hash != config.config_hash:
        raise InvalidTransition("this state belongs to another configuration")
    if state.phase is Phase.STOPPED:
        return state, ()  # terminal: nothing can make it act again
    match event:
        case Stop():
            return _stopped(state, "STOP_REQUESTED")
        case LeaseLost():
            return _stopped(state, "LEASE_LOST")
        case CommitOutcomeUnknown():
            return _stopped(state, "COMMIT_OUTCOME_UNKNOWN: re-read storage before any new run")
        case ProviderRestricted(kind):
            return (replace(state, phase=Phase.RESTRICTED, reason=kind, connected=False, in_flight=None),
                    (ReportRestriction(kind),))
        case RestrictionCleared(reference):
            if state.phase is not Phase.RESTRICTED or not reference.strip():
                raise InvalidTransition("a clearance needs a restriction and a reference")
            return replace(state, phase=Phase.DISCONNECTED, reason=None, reconnects=0, failures=0), ()
        case Notice(notice):
            return _notice(config, state, notice)
        case BackfillResult():
            return _result(config, state, event)
        case ClockRefused(request_id):
            if request_id != state.in_flight:
                return state, ()
            state = replace(state, in_flight=None)
            return _retry(config, state, "CLOCK_REFUSED") if state.phase is Phase.SYNCING else (state, ())
    if state.phase is Phase.RESTRICTED:
        if isinstance(event, Disconnected):
            return state, ()  # the connection closing under a restriction starts no reconnect
        raise InvalidTransition("restricted: no connection may be made")
    match event:
        case Start():
            if state.phase is not Phase.DISCONNECTED:
                raise InvalidTransition("already started")
            return replace(state, phase=Phase.CONNECTING), (Connect(),)
        case Connected():
            if state.phase is not Phase.CONNECTING or state.connected:
                raise InvalidTransition("not waiting for a connection")
            return replace(state, connected=True), (Subscribe(),)
        case Subscribed():
            if state.phase is not Phase.CONNECTING or not state.connected:
                raise InvalidTransition("not waiting for a subscription")
            if state.in_flight is not None:  # never two at once: run another when the old one reports
                return replace(state, phase=Phase.SYNCING, rerun=True, failures=0), ()
            return _backfill(config, replace(state, failures=0))
        case Disconnected():
            if state.phase is Phase.DISCONNECTED:
                return state, ()
            reconnects = state.reconnects + 1
            if reconnects > config.reconnect_budget:
                return _stopped(replace(state, connected=False), "RECONNECT_BUDGET_EXHAUSTED")
            return (replace(state, phase=Phase.CONNECTING, connected=False, reconnects=reconnects),
                    (Wait(_backoff(config, reconnects)), Connect()))
    raise InvalidTransition(f"unknown event {type(event).__name__}")


def _notice(config: RecoveryConfig, state: State, notice: KlineNotice) -> Result:
    if (notice.exchange, notice.symbol, notice.timeframe) != (config.exchange, config.symbol, config.timeframe):
        raise InvalidTransition("notice for another series")
    covered = state.verified.end_ms if state.verified else -1
    known = covered if state.newest_closed_ms is None else max(covered, state.newest_closed_ms)
    if not notice.closed or notice.open_time_ms <= known:  # forming, repeated or older: nothing new to reconcile
        return state, ()
    state = replace(state, newest_closed_ms=notice.open_time_ms)
    if state.phase not in (Phase.SYNCING, Phase.LIVE) or state.in_flight is not None:
        return state, ()  # remembered: the next or the running reconciliation is checked against it
    return _backfill(config, replace(state, failures=0), Wait(config.settle_ms))


def _result(config: RecoveryConfig, state: State, result: BackfillResult) -> Result:
    if result.request_id != state.in_flight:
        return state, ()  # stale or repeated: it proves nothing about the current request
    state = replace(state, in_flight=None)
    if state.phase is not Phase.SYNCING:
        return state, ()  # disconnected meanwhile: the next subscription reconciles again
    if (target_range(config, result.chosen_at_ms) != (result.start_ms, result.end_ms)
            or result.verified_at_ms < result.chosen_at_ms
            or (state.verified is not None and result.verified_at_ms < state.verified.verified_at_ms)):
        return _retry(config, state, "RESULT_RANGE_OR_TIME_MISMATCH")
    if (result.failure is not None or result.storage_reread is not True or result.remaining_missing != 0
            or result.deferred_slots != 0):
        return _retry(config, state, result.failure or "INCOMPLETE")
    state = replace(state, verified=Verified(result.start_ms, result.end_ms, result.verified_at_ms))
    if state.rerun:
        return _backfill(config, state)
    if state.newest_closed_ms is not None and state.newest_closed_ms > result.end_ms:
        return _retry(config, state, "NOTICED_CANDLE_NOT_YET_COVERED")
    return replace(state, phase=Phase.LIVE, reconnects=0, failures=0), ()
