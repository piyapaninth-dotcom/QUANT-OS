"""Pure policy for persistent provider restrictions (D-020, S3).

No database, network, clock or file access: every function takes the current time as an argument and returns a new
frozen state. The PostgreSQL gate (S6) will store this state and call these functions under a row lock; nothing uses
this module yet.

Invariants (each is tested):
  * `ban_until`, `cooldown_until` and `last_restriction_at` never move backwards.
  * An explicit provider duration of up to 7 days is never shortened; a longer one becomes a manual block.
  * Strikes rise once per episode (a restriction recorded while none is active) and the wait uses the count BEFORE
    that increment. They saturate at MAX_STRIKES (what the database column holds): never wrap, never reset, and the
    wait stays at its cap. A state outside 0..MAX_STRIKES is refused, not repaired. Expiry never resets them; only a
    success with proven, live ownership and no active restriction does.
  * A manual block (HTTP 451, or a duration over 7 days) is cleared only by `clear_manual_block`, which touches nothing
    else.
"""
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from enum import StrEnum

from tradeplat.market_data.providers.base import (
    GateOutcome,
    GeoRestricted,
    ProviderBanned,
    ProviderGateUnavailable,
    RateLimited,
    RestrictionKind,
    RetryAfter,
    RetryAfterKind,
)

MAX_PROVIDER_WAIT_S = 604_800  # 7 days: a larger explicit Retry-After needs a human
RATE_LIMIT_FLOOR_S = 60
RATE_LIMIT_CAP_S = 3_600
BAN_FLOOR_S = 120
UNREADABLE_RATE_LIMIT_FLOOR_S = 900
UNREADABLE_BAN_FLOOR_S = 3_600
MAX_STRIKES = 2_147_483_647  # the largest value of provider_state.strikes (a 32-bit Integer column)
ALLOWED_PROVIDERS = frozenset({"binance_spot"})  # the only row the gate may use (migration 0004 inserts it)
_MAX_SHIFT = 6  # 60 << 6 = 3840 is already above the cap, so a larger strike count never builds a huge integer
_STATUS_OF = {RestrictionKind.RATE_LIMIT: 429, RestrictionKind.BAN: 418, RestrictionKind.GEO: 451}


class Effective(StrEnum):
    CLEAR = "CLEAR"
    COOLDOWN = "COOLDOWN"
    BAN = "BAN"
    MANUAL_BLOCK = "MANUAL_BLOCK"


@dataclass(frozen=True)
class ProviderState:
    manual_block: bool = False
    ban_until: datetime | None = None
    cooldown_until: datetime | None = None
    strikes: int = 0
    last_kind: RestrictionKind | None = None  # history only, never used to allow or refuse
    last_http_status: int | None = None
    last_restriction_at: datetime | None = None
    requested_wait_s: int | None = None  # diagnostic: the over-7-days value that caused a manual block
    in_flight_holder: str | None = None
    in_flight_epoch: int = 0
    in_flight_until: datetime | None = None


def _check_time(now: datetime) -> None:
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")


def effective_restriction(state: ProviderState, now: datetime) -> Effective:
    """Derived, never stored: manual block, else an active ban, else an active cooldown, else clear."""
    _check_time(now)
    if state.manual_block:
        return Effective.MANUAL_BLOCK
    if state.ban_until is not None and state.ban_until > now:
        return Effective.BAN
    if state.cooldown_until is not None and state.cooldown_until > now:
        return Effective.COOLDOWN
    return Effective.CLEAR


def local_wait_s(kind: RestrictionKind, strikes_before: int) -> int:
    """The wait we impose with no usable provider value. 429: min(3600, 60 * 2^strikes); 418: 120; 451: none."""
    if strikes_before < 0:
        raise ValueError("strikes must not be negative")
    if kind is RestrictionKind.RATE_LIMIT:
        return min(RATE_LIMIT_CAP_S, RATE_LIMIT_FLOOR_S << min(strikes_before, _MAX_SHIFT))
    if kind is RestrictionKind.BAN:
        return BAN_FLOOR_S
    return 0


def restriction_wait_s(kind: RestrictionKind, retry_after: RetryAfter, strikes_before: int) -> int | None:
    """Seconds to wait, or None when the value is over 7 days (manual block). Never below the local wait, and a valid
    provider value is never shortened or capped."""
    local = local_wait_s(kind, strikes_before)
    if retry_after.kind is RetryAfterKind.ABSENT:
        return local
    if retry_after.kind is RetryAfterKind.VALID:
        seconds = retry_after.seconds or 0  # a VALID value always carries its seconds
        return None if seconds > MAX_PROVIDER_WAIT_S else max(seconds, local)
    floor = UNREADABLE_BAN_FLOOR_S if kind is RestrictionKind.BAN else UNREADABLE_RATE_LIMIT_FLOOR_S
    return max(local, floor)


def _later(old: datetime | None, new: datetime) -> datetime:
    return new if old is None or new > old else old


def record_restriction(state: ProviderState, kind: RestrictionKind, http_status: int, retry_after: RetryAfter,
                       now: datetime) -> ProviderState:
    """Apply one provider restriction. Only ever extends; needs no ownership of the in-flight marker."""
    _check_time(now)
    if _STATUS_OF[kind] != http_status:
        raise ValueError(f"{kind} does not go with HTTP {http_status}")
    if not 0 <= state.strikes <= MAX_STRIKES:
        raise ValueError("strikes must be between 0 and MAX_STRIKES")
    active = effective_restriction(state, now) is not Effective.CLEAR
    new_strikes = state.strikes if active else min(state.strikes + 1, MAX_STRIKES)
    changes: dict[str, object] = {
        "last_kind": kind, "last_http_status": http_status,
        "last_restriction_at": _later(state.last_restriction_at, now),
    }
    if kind is RestrictionKind.GEO:  # a geographic refusal is not an episode and is never counted as a strike
        return replace(state, manual_block=True, **changes)  # type: ignore[arg-type]
    wait = restriction_wait_s(kind, retry_after, state.strikes)  # strikes BEFORE this episode is counted
    local = local_wait_s(kind, state.strikes)
    if wait is None:  # over 7 days: keep the local wait too, and hand the rest to a human
        wait = local
        changes["manual_block"] = True
        changes["requested_wait_s"] = retry_after.seconds
    column = "ban_until" if kind is RestrictionKind.BAN else "cooldown_until"
    changes[column] = _later(getattr(state, column), now + timedelta(seconds=wait))
    changes["strikes"] = new_strikes
    return replace(state, **changes)  # type: ignore[arg-type]


def clear_manual_block(state: ProviderState) -> ProviderState:
    """Audited manual clearance: lifts the block only. Ban, cooldown and strikes stay as they are."""
    return replace(state, manual_block=False, requested_wait_s=None)


def _owns_live_marker(state: ProviderState, holder: str, epoch: int, now: datetime) -> bool:
    return (state.in_flight_holder == holder and state.in_flight_epoch == epoch
            and state.in_flight_until is not None and state.in_flight_until > now)


def finish(state: ProviderState, holder: str, epoch: int, outcome: GateOutcome, now: datetime) -> ProviderState:
    """The holder's cycle is over. Without a live marker owned by this holder and epoch nothing changes (a late or
    foreign finish must not reset anything). UNKNOWN keeps the marker until it expires. SUCCESS also resets strikes,
    but only when no restriction is active."""
    _check_time(now)
    if outcome is GateOutcome.UNKNOWN or not _owns_live_marker(state, holder, epoch, now):
        return state
    cleared = replace(state, in_flight_holder=None, in_flight_until=None)
    if outcome is GateOutcome.SUCCESS and effective_restriction(state, now) is Effective.CLEAR:
        return replace(cleared, strikes=0)
    return cleared


def validate_provider(provider: object) -> str:
    """The provider identity rule for the gate: an exact, case-sensitive match with ALLOWED_PROVIDERS. No trimming,
    no normalisation and no fallback to another name: anything else fails closed."""
    if not isinstance(provider, str) or provider not in ALLOWED_PROVIDERS:
        raise ProviderGateUnavailable("provider is not an allowed provider_state name", request_sent=False)
    return provider


def require_state(provider: object, state: ProviderState | None) -> ProviderState:
    """What the gate does with the row it read (None = no row). A missing row refuses: it is never created here, and it
    is never read as "no restriction"."""
    name = validate_provider(provider)
    if state is None:
        raise ProviderGateUnavailable(f"no provider_state row for {name!r}: refusing", request_sent=False)
    return state


class SessionLost(ProviderGateUnavailable):
    """This gate session held the in-flight marker and no longer does (expired or displaced). It never resumes."""


def authorize_request(state: ProviderState, holder: str, held_epoch: int | None, now: datetime,
                      ttl: timedelta) -> ProviderState:
    """Decide whether ONE request may be sent now, and return the state to save if so (the caller commits it before
    any send). Order, as in D-020: manual block, active ban, active cooldown, then the in-flight marker.

    `held_epoch` is None for a session that has never held the marker: it takes a free or expired one (epoch + 1; an
    expired marker is simply overwritten) and refuses a live foreign one. A session that HAS held it must still own it
    (same holder, same epoch, not expired) and then extends it; otherwise it is lost for good (SessionLost) and the
    caller must build a new session with a new holder id. Every refusal is raised with request_sent=False."""
    _check_time(now)
    effective = effective_restriction(state, now)
    if effective is Effective.MANUAL_BLOCK:
        raise GeoRestricted("manual block: cleared only by an audited manual command", request_sent=False)
    if effective is Effective.BAN and state.ban_until is not None:
        raise ProviderBanned("a provider ban is in force", retry_after_s=(state.ban_until - now).total_seconds(),
                             request_sent=False)
    if effective is Effective.COOLDOWN and state.cooldown_until is not None:
        raise RateLimited("a provider cooldown is in force",
                          retry_after_s=(state.cooldown_until - now).total_seconds(), request_sent=False)
    live = state.in_flight_until is not None and state.in_flight_until > now
    if held_epoch is not None:
        if not (state.in_flight_holder == holder and state.in_flight_epoch == held_epoch and live):
            raise SessionLost("this gate session no longer holds the in-flight marker: build a new session",
                              request_sent=False)
        return replace(state, in_flight_until=now + ttl)
    if live:
        raise ProviderGateUnavailable("another session holds the in-flight marker", request_sent=False)
    return replace(state, in_flight_holder=holder, in_flight_epoch=state.in_flight_epoch + 1,
                   in_flight_until=now + ttl)
