"""Pure provider-restriction policy (D-020, S3). No database, network or real clock."""
from dataclasses import FrozenInstanceError, replace
from datetime import UTC, datetime, timedelta

import pytest

from tradeplat.market_data.provider_state import (
    ALLOWED_PROVIDERS,
    MAX_STRIKES,
    Effective,
    ProviderState,
    SessionLost,
    authorize_request,
    clear_manual_block,
    effective_restriction,
    finish,
    local_wait_s,
    record_restriction,
    require_state,
    restriction_wait_s,
    validate_provider,
)
from tradeplat.market_data.providers.base import (
    GateOutcome,
    GeoRestricted,
    ProviderBanned,
    ProviderGateUnavailable,
    RateLimited,
    RestrictionKind,
    RetryAfter,
    RetryAfterKind,
    classify_retry_after,
)

T0 = datetime(2026, 12, 9, 12, 0, tzinfo=UTC)
RL, BAN, GEO = RestrictionKind.RATE_LIMIT, RestrictionKind.BAN, RestrictionKind.GEO
STATUS = {RL: 429, BAN: 418, GEO: 451}
ABSENT = RetryAfter(RetryAfterKind.ABSENT)
UNREADABLE = RetryAfter(RetryAfterKind.UNREADABLE)


def valid(n: int) -> RetryAfter:
    return RetryAfter(RetryAfterKind.VALID, n)


def rec(state, kind, retry_after=ABSENT, at=T0):
    return record_restriction(state, kind, STATUS[kind], retry_after, at)


def secs(until, at=T0):
    return (until - at).total_seconds()


# --- Retry-After classification ---

@pytest.mark.parametrize("raw,kind,seconds", [
    (None, RetryAfterKind.ABSENT, None),
    ("1", RetryAfterKind.VALID, 1), ("30", RetryAfterKind.VALID, 30), (" 45 ", RetryAfterKind.VALID, 45),
    ("007", RetryAfterKind.VALID, 7), ("999999999", RetryAfterKind.VALID, 999_999_999),
    ("0", RetryAfterKind.UNREADABLE, None), ("00", RetryAfterKind.UNREADABLE, None),
    ("-5", RetryAfterKind.UNREADABLE, None), ("+5", RetryAfterKind.UNREADABLE, None),
    ("", RetryAfterKind.UNREADABLE, None), ("  ", RetryAfterKind.UNREADABLE, None),
    ("abc", RetryAfterKind.UNREADABLE, None), ("1.5", RetryAfterKind.UNREADABLE, None),
    ("5, 10", RetryAfterKind.UNREADABLE, None), ("1e3", RetryAfterKind.UNREADABLE, None),
    ("Wed, 21 Oct 2026 07:28:00 GMT", RetryAfterKind.UNREADABLE, None),
    ("1000000000", RetryAfterKind.UNREADABLE, None), ("99999999999999999999", RetryAfterKind.UNREADABLE, None),
    ("٣٠", RetryAfterKind.UNREADABLE, None),  # non-ASCII digits are not accepted
])
def test_retry_after_classification(raw, kind, seconds):
    assert classify_retry_after(raw) == RetryAfter(kind, seconds)


# --- waits ---

@pytest.mark.parametrize("strikes,expected", [(0, 60), (1, 120), (2, 240), (3, 480), (4, 960), (5, 1920),
                                              (6, 3600), (7, 3600), (50, 3600), (10**9, 3600)])
def test_429_local_escalation_is_capped_and_never_builds_a_huge_integer(strikes, expected):
    assert local_wait_s(RL, strikes) == expected


def test_418_local_floor_and_geo_and_negative_strikes():
    assert local_wait_s(BAN, 0) == local_wait_s(BAN, 99) == 120
    assert local_wait_s(GEO, 0) == 0
    with pytest.raises(ValueError):
        local_wait_s(RL, -1)


@pytest.mark.parametrize("kind,retry_after,strikes,expected", [
    (RL, ABSENT, 0, 60), (RL, ABSENT, 2, 240), (BAN, ABSENT, 0, 120),
    (RL, valid(1), 0, 60), (RL, valid(90), 0, 90), (RL, valid(90), 3, 480),  # never below the local wait
    (BAN, valid(5), 0, 120), (BAN, valid(500), 0, 500),
    (RL, valid(604_800), 0, 604_800),  # exactly 7 days is honoured in full, never capped
    (RL, valid(604_799), 0, 604_799), (BAN, valid(604_800), 0, 604_800),
    (RL, valid(604_801), 0, None), (BAN, valid(999_999_999), 0, None),  # over 7 days: manual review
    (RL, UNREADABLE, 0, 900), (RL, UNREADABLE, 6, 3600), (BAN, UNREADABLE, 0, 3600),
])
def test_restriction_wait_table(kind, retry_after, strikes, expected):
    assert restriction_wait_s(kind, retry_after, strikes) == expected


# --- effective restriction ---

def test_effective_precedence_and_expiry():
    s = ProviderState(ban_until=T0 + timedelta(seconds=10), cooldown_until=T0 + timedelta(seconds=100), strikes=3)
    assert effective_restriction(s, T0) is Effective.BAN
    assert effective_restriction(s, T0 + timedelta(seconds=10)) is Effective.COOLDOWN  # ban ends exactly at its time
    assert effective_restriction(s, T0 + timedelta(seconds=100)) is Effective.CLEAR  # history alone does not restrict
    assert effective_restriction(replace(s, manual_block=True), T0 + timedelta(days=9)) is Effective.MANUAL_BLOCK
    assert effective_restriction(ProviderState(), T0) is Effective.CLEAR


def test_naive_times_are_refused():
    naive = datetime(2026, 12, 9, 12, 0)
    with pytest.raises(ValueError):
        effective_restriction(ProviderState(), naive)
    with pytest.raises(ValueError):
        rec(ProviderState(), RL, at=naive)
    with pytest.raises(ValueError):
        finish(ProviderState(), "h", 1, GateOutcome.SUCCESS, naive)


# --- episodes and strikes ---

def test_first_second_third_429_episodes_escalate_using_the_count_before_the_episode():
    state, now, waits = ProviderState(), T0, []
    for _ in range(3):
        state = rec(state, RL, at=now)
        waits.append(secs(state.cooldown_until, now))
        now = state.cooldown_until + timedelta(seconds=1)  # the cooldown expires, a new episode starts
    assert waits == [60, 120, 240] and state.strikes == 3


def test_repeated_restrictions_during_one_episode_add_one_strike_and_never_shorten():
    s1 = rec(ProviderState(), RL)
    s2 = rec(s1, RL, at=T0 + timedelta(seconds=5))
    s3 = rec(s2, RL, valid(5), at=T0 + timedelta(seconds=6))
    assert s1.strikes == s2.strikes == s3.strikes == 1
    # the wait uses the strikes already counted (1): a repeat is 120 s from its own time and never shrinks the old one
    assert s2.cooldown_until == T0 + timedelta(seconds=125) and s3.cooldown_until == T0 + timedelta(seconds=126)
    assert s2.cooldown_until >= s1.cooldown_until


def test_a_longer_value_during_an_episode_extends():
    s1 = rec(ProviderState(), RL)
    s2 = rec(s1, RL, valid(500), at=T0 + timedelta(seconds=1))
    assert s2.cooldown_until == T0 + timedelta(seconds=501) and s2.strikes == 1


def test_active_418_then_429_keeps_the_ban_and_adds_no_strike():
    banned = rec(ProviderState(), BAN)
    after = rec(banned, RL, at=T0 + timedelta(seconds=10))
    assert after.ban_until == banned.ban_until and after.strikes == 1
    assert after.cooldown_until == T0 + timedelta(seconds=130)  # strikes already 1: 120 s from t+10
    assert effective_restriction(after, T0 + timedelta(seconds=11)) is Effective.BAN


def test_active_429_then_418_sets_a_ban_and_adds_no_strike():
    limited = rec(ProviderState(), RL)
    after = rec(limited, BAN, at=T0 + timedelta(seconds=10))
    assert after.strikes == 1 and after.cooldown_until == limited.cooldown_until
    assert after.ban_until == T0 + timedelta(seconds=130)
    assert effective_restriction(after, T0 + timedelta(seconds=11)) is Effective.BAN


def test_expired_418_then_429_is_a_new_episode_with_the_old_strike_counted():
    banned = rec(ProviderState(), BAN)
    later = T0 + timedelta(seconds=500)
    assert effective_restriction(banned, later) is Effective.CLEAR
    after = rec(banned, RL, at=later)
    assert after.strikes == 2 and secs(after.cooldown_until, later) == 120  # 60 * 2^1: strikes BEFORE the new one


def test_418_wait_does_not_escalate_with_strikes():
    state = ProviderState(strikes=9)
    assert secs(rec(state, BAN).ban_until) == 120


def test_very_large_strike_counts_are_fast_and_capped():
    assert local_wait_s(RL, 10**12) == 3600  # the formula alone stays bounded for any count
    s = rec(ProviderState(strikes=MAX_STRIKES - 1), RL)
    assert secs(s.cooldown_until) == 3600 and s.strikes == MAX_STRIKES


def test_an_older_time_never_moves_a_restriction_backwards():
    s1 = rec(ProviderState(), RL, valid(1000), at=T0 + timedelta(seconds=100))
    s2 = rec(s1, RL, at=T0)  # an out-of-order, earlier observation
    assert s2.cooldown_until == s1.cooldown_until
    assert s2.last_restriction_at == s1.last_restriction_at == T0 + timedelta(seconds=100)


def test_kind_and_status_must_agree():
    for kind, bad in [(RL, 418), (BAN, 429), (GEO, 429)]:
        with pytest.raises(ValueError):
            record_restriction(ProviderState(), kind, bad, ABSENT, T0)


# --- retry-after through record_restriction ---

def test_record_with_valid_unreadable_and_oversized_values():
    assert secs(rec(ProviderState(), RL, valid(90)).cooldown_until) == 90
    assert secs(rec(ProviderState(), RL, UNREADABLE).cooldown_until) == 900
    assert secs(rec(ProviderState(), BAN, UNREADABLE).ban_until) == 3600
    assert secs(rec(ProviderState(), BAN).ban_until) == 120
    at_limit = rec(ProviderState(), RL, valid(604_800))
    assert secs(at_limit.cooldown_until) == 604_800 and not at_limit.manual_block
    over = rec(ProviderState(), RL, valid(604_801))
    assert over.manual_block and over.requested_wait_s == 604_801 and secs(over.cooldown_until) == 60
    ban_over = rec(ProviderState(), BAN, valid(10**8))
    assert ban_over.manual_block and secs(ban_over.ban_until) == 120


# --- 451 and manual block ---

def test_451_sets_a_manual_block_and_no_strike_or_timer():
    s = rec(ProviderState(), GEO)
    assert s.manual_block and s.strikes == 0 and s.ban_until is None and s.cooldown_until is None
    assert s.last_kind is GEO and s.last_http_status == 451
    assert effective_restriction(s, T0 + timedelta(days=365)) is Effective.MANUAL_BLOCK


def test_451_with_active_restrictions_keeps_them_and_the_strikes():
    busy = rec(rec(ProviderState(), RL), BAN, at=T0 + timedelta(seconds=1))
    s = rec(busy, GEO, at=T0 + timedelta(seconds=2))
    assert (s.ban_until, s.cooldown_until, s.strikes) == (busy.ban_until, busy.cooldown_until, busy.strikes)
    assert effective_restriction(s, T0 + timedelta(seconds=3)) is Effective.MANUAL_BLOCK


def test_a_429_while_manually_blocked_adds_no_strike():
    blocked = rec(ProviderState(strikes=2), GEO)
    assert rec(blocked, RL, at=T0 + timedelta(days=2)).strikes == 2


def test_manual_clearance_touches_only_the_block():
    busy = rec(rec(rec(ProviderState(), RL), BAN, at=T0 + timedelta(seconds=1)), GEO, at=T0 + timedelta(seconds=2))
    cleared = clear_manual_block(busy)
    assert not cleared.manual_block
    assert cleared == replace(busy, manual_block=False)  # ban, cooldown, strikes, history all unchanged
    assert effective_restriction(cleared, T0 + timedelta(seconds=3)) is Effective.BAN
    over = clear_manual_block(rec(ProviderState(), RL, valid(10**8 // 100 * 100 + 604_801)))
    assert over.requested_wait_s is None and not over.manual_block


# --- finish and ownership ---

LIVE = replace(ProviderState(), strikes=3, in_flight_holder="h1", in_flight_epoch=7,
               in_flight_until=T0 + timedelta(seconds=60))


def test_success_with_matching_live_ownership_resets_strikes_and_clears_the_marker():
    s = finish(LIVE, "h1", 7, GateOutcome.SUCCESS, T0)
    assert s.strikes == 0 and s.in_flight_holder is None and s.in_flight_until is None
    assert s.in_flight_epoch == 7  # the epoch is never reused


@pytest.mark.parametrize("holder,epoch", [("h2", 7), ("h1", 6), ("h1", 8)])
def test_success_with_mismatching_ownership_changes_nothing(holder, epoch):
    assert finish(LIVE, holder, epoch, GateOutcome.SUCCESS, T0) == LIVE


def test_a_late_success_after_the_marker_expired_resets_nothing():
    assert finish(LIVE, "h1", 7, GateOutcome.SUCCESS, T0 + timedelta(seconds=60)) == LIVE
    assert finish(LIVE, "h1", 7, GateOutcome.SUCCESS, T0 + timedelta(hours=1)).strikes == 3


def test_a_success_with_no_marker_resets_nothing():
    assert finish(ProviderState(strikes=2), "h1", 1, GateOutcome.SUCCESS, T0).strikes == 2


def test_success_while_a_restriction_is_active_clears_the_marker_but_keeps_strikes():
    busy = rec(LIVE, RL)  # strikes 3 -> 4, cooldown active
    s = finish(busy, "h1", 7, GateOutcome.SUCCESS, T0 + timedelta(seconds=1))
    assert s.in_flight_holder is None and s.strikes == busy.strikes == 4


def test_success_while_manually_blocked_keeps_strikes():
    blocked = rec(LIVE, GEO)
    assert finish(blocked, "h1", 7, GateOutcome.SUCCESS, T0).strikes == 3


def test_a_known_failure_clears_the_marker_but_never_resets_strikes():
    s = finish(LIVE, "h1", 7, GateOutcome.FAILED, T0)
    assert s.in_flight_holder is None and s.strikes == 3


def test_an_unknown_outcome_keeps_the_marker_until_it_expires():
    assert finish(LIVE, "h1", 7, GateOutcome.UNKNOWN, T0) == LIVE


def test_expiry_alone_resets_nothing():
    later = T0 + timedelta(days=30)
    s = rec(ProviderState(), RL)
    assert effective_restriction(s, later) is Effective.CLEAR and s.strikes == 1  # still 1: only a success resets


# --- immutability and determinism ---

def test_states_are_frozen_and_inputs_are_not_mutated():
    s = ProviderState()
    with pytest.raises(FrozenInstanceError):
        s.strikes = 1  # type: ignore[misc]
    rec(s, RL)
    assert s == ProviderState()


def test_identical_inputs_give_identical_outputs():
    a = rec(rec(ProviderState(), RL), BAN, valid(300), at=T0 + timedelta(seconds=3))
    b = rec(rec(ProviderState(), RL), BAN, valid(300), at=T0 + timedelta(seconds=3))
    assert a == b


def test_the_module_imports_nothing_with_io():
    from pathlib import Path

    import tradeplat.market_data.provider_state as mod

    text = Path(mod.__file__).read_text(encoding="utf-8")
    for word in ("sqlalchemy", "httpx", "import time", "datetime.now", "utcnow", "open(", "socket", "psycopg"):
        assert word not in text


# --- strike saturation ---

def test_the_strike_limit_is_what_the_database_column_holds():
    from sqlalchemy import BigInteger, Integer

    from tradeplat.db import ProviderStateRow

    assert MAX_STRIKES == 2**31 - 1
    column_type = ProviderStateRow.__table__.c.strikes.type
    assert isinstance(column_type, Integer) and not isinstance(column_type, BigInteger)


@pytest.mark.parametrize("before", [MAX_STRIKES - 2, MAX_STRIKES - 1, MAX_STRIKES])
def test_a_new_episode_saturates_at_the_maximum_and_never_wraps_or_resets(before):
    s = rec(ProviderState(strikes=before), RL)
    assert s.strikes == min(before + 1, MAX_STRIKES) and s.strikes >= before


def test_at_the_maximum_the_wait_stays_at_its_cap_and_nothing_is_shortened():
    state = ProviderState(strikes=MAX_STRIKES)
    first = rec(state, RL)
    assert first.strikes == MAX_STRIKES and secs(first.cooldown_until) == 3600
    assert secs(rec(state, BAN).ban_until) == 120
    assert secs(rec(state, RL, valid(7200)).cooldown_until) == 7200  # a longer provider value still wins
    later = T0 + timedelta(seconds=7200)  # the cooldown ended, so this is a new episode again
    again = rec(first, RL, at=later)
    assert again.strikes == MAX_STRIKES and secs(again.cooldown_until, later) == 3600
    assert again.cooldown_until >= first.cooldown_until


def test_saturation_never_lowers_a_restriction_already_in_force():
    banned = rec(ProviderState(strikes=MAX_STRIKES), BAN)
    after = rec(banned, RL, at=T0 + timedelta(seconds=1))
    assert after.ban_until == banned.ban_until and after.strikes == MAX_STRIKES


@pytest.mark.parametrize("bad", [MAX_STRIKES + 1, 10**12, -1])
def test_a_strike_count_the_database_cannot_hold_is_refused_not_repaired(bad):
    with pytest.raises(ValueError):
        rec(ProviderState(strikes=bad), RL)


def test_a_success_still_resets_a_saturated_count():
    live = ProviderState(strikes=MAX_STRIKES, in_flight_holder="h", in_flight_epoch=1,
                         in_flight_until=T0 + timedelta(seconds=60))
    assert finish(live, "h", 1, GateOutcome.SUCCESS, T0).strikes == 0


# --- provider identity ---

def test_only_binance_spot_is_an_allowed_provider():
    assert ALLOWED_PROVIDERS == frozenset({"binance_spot"})
    assert validate_provider("binance_spot") == "binance_spot"


@pytest.mark.parametrize("name", ["", " binance_spot", "binance_spot ", "BINANCE_SPOT", "Binance_Spot", "binance",
                                  "binance_spot\n", "binance_spot\x00", "bybit_spot", "binance_futures", "other",
                                  "binance-spot", "binance_spot'--", None, 1, b"binance_spot", ("binance_spot",)])
def test_every_other_name_fails_closed_as_unsent(name):
    with pytest.raises(ProviderGateUnavailable) as caught:
        validate_provider(name)
    assert caught.value.proven_unsent
    with pytest.raises(ProviderGateUnavailable):
        require_state(name, ProviderState())  # a row for it, even a clear one, is never accepted


def test_a_missing_row_refuses_and_is_never_read_as_no_restriction():
    with pytest.raises(ProviderGateUnavailable) as caught:
        require_state("binance_spot", None)
    assert caught.value.proven_unsent and "no provider_state row" in str(caught.value)


def test_a_present_row_is_returned_untouched_and_nothing_is_created():
    row = ProviderState(strikes=2)
    assert require_state("binance_spot", row) is row


# --- authorize_request: one request, one marker decision ---

TTL = timedelta(seconds=60)


def auth(state, holder="A", held=None, at=T0):
    return authorize_request(state, holder, held, at, TTL)


def test_a_clear_state_gives_the_first_session_epoch_one_and_a_live_marker():
    new = auth(ProviderState())
    assert (new.in_flight_holder, new.in_flight_epoch, new.in_flight_until) == ("A", 1, T0 + TTL)


def test_the_epoch_only_goes_up_across_sessions():
    first = auth(ProviderState())
    freed = replace(first, in_flight_holder=None, in_flight_until=None)  # a finish cleared it; the epoch stays
    second = auth(freed, holder="B")
    assert second.in_flight_epoch == 2 and second.in_flight_holder == "B"
    expired = auth(second, holder="C", at=T0 + TTL + timedelta(seconds=1))  # an expired marker is overwritten
    assert expired.in_flight_epoch == 3 and expired.in_flight_holder == "C"


def test_a_live_foreign_marker_is_refused_as_unsent_and_changes_nothing():
    held = auth(ProviderState())
    with pytest.raises(ProviderGateUnavailable) as caught:
        auth(held, holder="B", at=T0 + timedelta(seconds=30))
    assert caught.value.proven_unsent and not isinstance(caught.value, SessionLost)


def test_a_marker_is_expired_exactly_at_its_time():
    held = auth(ProviderState())
    assert auth(held, holder="B", at=T0 + TTL).in_flight_holder == "B"


def test_the_owner_extends_its_marker_and_keeps_its_epoch():
    held = auth(ProviderState())
    later = T0 + timedelta(seconds=40)
    again = auth(held, held=1, at=later)
    assert again.in_flight_epoch == 1 and again.in_flight_until == later + TTL


@pytest.mark.parametrize("state_change,case", [
    ({"in_flight_until": T0 + timedelta(seconds=5)}, "expired"),
    ({"in_flight_holder": "B", "in_flight_epoch": 2}, "displaced by another session"),
    ({"in_flight_epoch": 2}, "wrong epoch"),
    ({"in_flight_holder": None, "in_flight_until": None}, "cleared"),
])
def test_a_session_that_lost_its_marker_never_resumes(state_change, case):
    held = auth(ProviderState())
    lost = replace(held, **state_change)
    with pytest.raises(SessionLost) as caught:
        auth(lost, held=1, at=T0 + timedelta(seconds=10))
    assert caught.value.proven_unsent, case
    assert isinstance(caught.value, ProviderGateUnavailable)


def test_restrictions_are_refused_before_the_marker_is_looked_at():
    cases = [
        (replace(ProviderState(), manual_block=True), GeoRestricted),
        (rec(ProviderState(), BAN), ProviderBanned),
        (rec(ProviderState(), RL), RateLimited),
        (rec(ProviderState(), GEO), GeoRestricted),
    ]
    for state, error in cases:
        with pytest.raises(error) as caught:
            auth(state, at=T0 + timedelta(seconds=1))
        assert caught.value.proven_unsent
    ban = rec(ProviderState(), BAN)
    with pytest.raises(ProviderBanned) as banned:
        auth(ban, at=T0 + timedelta(seconds=20))
    assert banned.value.retry_after_s == 100.0  # what is left of the 120 s
    held_and_banned = replace(rec(ProviderState(), RL), in_flight_holder="A", in_flight_epoch=1,
                              in_flight_until=T0 + TTL)
    with pytest.raises(RateLimited):  # the owner is refused too: a cooldown beats its own marker
        auth(held_and_banned, held=1, at=T0 + timedelta(seconds=1))


def test_an_expired_restriction_no_longer_refuses():
    banned = rec(ProviderState(), BAN)
    assert auth(banned, at=T0 + timedelta(seconds=121)).in_flight_epoch == 1


def test_authorize_never_touches_strikes_or_restrictions():
    state = replace(rec(ProviderState(strikes=4), RL), cooldown_until=T0)  # already expired
    new = auth(state, at=T0 + timedelta(seconds=1))
    assert (new.strikes, new.cooldown_until, new.manual_block) == (state.strikes, state.cooldown_until, False)


def test_authorize_needs_an_aware_time():
    with pytest.raises(ValueError):
        authorize_request(ProviderState(), "A", None, datetime(2026, 12, 9), TTL)
