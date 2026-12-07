import ast
import inspect

import pytest

from tests.test_market_data_validation import candle
from tradeplat.core.timeframes import Timeframe as TF
from tradeplat.market_data import trusted_clock
from tradeplat.market_data.closure import (
    DEFAULT_SETTLE_MS,
    MAX_OFFSET_AGE_MS,
    MAX_OFFSET_MS,
    OFFSET_WARN_MS,
    ClockOffset,
    ClosureState,
    closure_state,
    exchange_now_ms,
)
from tradeplat.market_data.trusted_clock import ClockRefusal, TrustedNow, trusted_now
from tradeplat.market_data.validation import RejectReason, normalize_batch

L = 1_000_000_000  # an arbitrary local time
HOUR = TF.H1.duration_ms


def off(offset_ms, measured_at=L):
    return ClockOffset(offset_ms, measured_at)


def ok(result):
    assert isinstance(result, TrustedNow), result
    return result


# --- refusals from the authoritative validator ---

def test_missing_offset():
    assert trusted_now(L, None) is ClockRefusal.NO_OFFSET


@pytest.mark.parametrize("offset_ms", [MAX_OFFSET_MS + 1, -MAX_OFFSET_MS - 1])
def test_implausible_offset(offset_ms):
    assert trusted_now(L, off(offset_ms)) is ClockRefusal.OFFSET_NOT_TRUSTED


@pytest.mark.parametrize("offset_ms", [MAX_OFFSET_MS, -MAX_OFFSET_MS])
def test_offset_at_the_limit_is_accepted(offset_ms):
    ok(trusted_now(L, off(offset_ms)))


def test_offset_age_boundary():
    ok(trusted_now(L + MAX_OFFSET_AGE_MS, off(0)))
    assert trusted_now(L + MAX_OFFSET_AGE_MS + 1, off(0)) is ClockRefusal.OFFSET_NOT_TRUSTED


def test_local_time_earlier_than_the_measurement_is_refused():
    assert trusted_now(L - 1, off(0)) is ClockRefusal.OFFSET_NOT_TRUSTED
    ok(trusted_now(L, off(0)))  # exactly at the measurement is fine


@pytest.mark.parametrize("age", [-1, 0, 1, MAX_OFFSET_AGE_MS - 1, MAX_OFFSET_AGE_MS, MAX_OFFSET_AGE_MS + 1])
@pytest.mark.parametrize("offset_ms", [0, 5, -5, MAX_OFFSET_MS, MAX_OFFSET_MS + 1, -MAX_OFFSET_MS - 1])
def test_refuses_exactly_when_the_authority_does(age, offset_ms):
    o = off(offset_ms)
    now = L + age
    authority = exchange_now_ms(now, o)
    result = trusted_now(now, o)
    assert (authority is None) == (result is ClockRefusal.OFFSET_NOT_TRUSTED)
    if authority is not None:
        assert ok(result).exchange_ms == authority


# --- suspicious offsets ---

def test_warning_threshold():
    assert ok(trusted_now(L, off(OFFSET_WARN_MS))).suspicious is False
    assert ok(trusted_now(L, off(-OFFSET_WARN_MS))).suspicious is False
    assert ok(trusted_now(L, off(OFFSET_WARN_MS + 1))).suspicious is True
    assert ok(trusted_now(L, off(-OFFSET_WARN_MS - 1))).suspicious is True


def test_suspicious_but_plausible_is_accepted_and_flagged():
    r = ok(trusted_now(L, off(2_001)))
    assert r.suspicious and r.exchange_ms == L + 2_001


# --- the two clocks ---

def test_exchange_ahead_of_local_uses_local():
    r = ok(trusted_now(L, off(5_000)))
    assert (r.local_ms, r.exchange_ms, r.effective_ms) == (L, L + 5_000, L)


def test_exchange_behind_local_uses_exchange():
    r = ok(trusted_now(L, off(-5_000)))
    assert (r.local_ms, r.exchange_ms, r.effective_ms) == (L, L - 5_000, L - 5_000)


def test_equal_clocks():
    r = ok(trusted_now(L, off(0)))
    assert r.local_ms == r.exchange_ms == r.effective_ms == L


# --- history checks ---

def test_local_clock_regression_is_refused():
    prev = ok(trusted_now(L, off(0)))
    assert trusted_now(L - 1, off(0, L - 10), prev) is ClockRefusal.LOCAL_CLOCK_BACKWARDS


def test_effective_time_regression_is_refused():
    prev = ok(trusted_now(L, off(-1_000)))  # effective L-1000
    # a re-measurement says the exchange is 3 s behind: local did not go back, effective did
    assert trusted_now(L + 500, off(-3_000, L + 500), prev) is ClockRefusal.EFFECTIVE_TIME_REGRESSED


def test_equal_times_are_not_a_regression():
    prev = ok(trusted_now(L, off(-1_000)))
    again = ok(trusted_now(L, off(-1_000), prev))
    assert again == prev


def test_authority_refusal_beats_history_checks():
    prev = ok(trusted_now(L, off(0)))
    # local went backwards AND the offset is implausible: the authority's refusal is the answer
    assert trusted_now(L - 1, off(MAX_OFFSET_MS + 1, L - 1), prev) is ClockRefusal.OFFSET_NOT_TRUSTED
    # local went backwards AND the measurement is in the future of local: still the authority's reason
    assert trusted_now(L - 1, off(0, L), prev) is ClockRefusal.OFFSET_NOT_TRUSTED
    # both history checks fail: the local-clock reason comes first
    prev2 = ok(trusted_now(L, off(0)))
    assert trusted_now(L - 5, off(-3_000, L - 5), prev2) is ClockRefusal.LOCAL_CLOCK_BACKWARDS


def test_a_refusal_carries_no_time():
    for refusal in (
        trusted_now(L, None),
        trusted_now(L, off(MAX_OFFSET_MS + 1)),
        trusted_now(L - 1, off(0, L), ok(trusted_now(L - 100, off(0, L - 100)))),
    ):
        assert isinstance(refusal, ClockRefusal)
        assert not isinstance(refusal, TrustedNow)
        assert not hasattr(refusal, "effective_ms")
        assert not isinstance(refusal, int)


def test_a_failing_cycle_cannot_reuse_the_previous_time():
    prev = ok(trusted_now(L, off(0)))
    later = L + MAX_OFFSET_AGE_MS + 1  # the old measurement is now too old
    assert trusted_now(later, off(0), prev) is ClockRefusal.OFFSET_NOT_TRUSTED  # not `prev`, not a time


def test_recovery_after_a_refusal():
    prev = ok(trusted_now(L, off(0)))
    assert trusted_now(L - 1, off(0, L - 1), prev) is ClockRefusal.LOCAL_CLOCK_BACKWARDS
    # `prev` is kept (the refusal did not replace it); local time catches up and a fresh measurement arrives
    r = ok(trusted_now(L + 10, off(0, L + 10), prev))
    assert r.effective_ms == L + 10
    # and after a stale-offset refusal, a new measurement recovers
    assert trusted_now(L + MAX_OFFSET_AGE_MS + 20, off(0, L + 10), r) is ClockRefusal.OFFSET_NOT_TRUSTED
    ok(trusted_now(L + MAX_OFFSET_AGE_MS + 20, off(0, L + MAX_OFFSET_AGE_MS + 20), r))


def test_restart_without_history_is_deterministic():
    assert trusted_now(L, off(0), None) == trusted_now(L, off(0))
    # no history, so a time earlier than anything before the restart is accepted: not detectable by 2.3a
    ok(trusted_now(L - 10_000, off(0, L - 10_000), None))


# --- purity ---

def test_same_inputs_same_results():
    o, prev = off(-1_000), ok(trusted_now(L - 5, off(-1_000, L - 5)))
    assert trusted_now(L, o, prev) == trusted_now(L, o, prev)
    assert trusted_now(L, None) is trusted_now(L, None)


def test_inputs_are_not_changed():
    o = off(-1_000)
    prev = ok(trusted_now(L - 5, off(-1_000, L - 5)))
    before = (o.offset_ms, o.measured_at_ms, prev)
    trusted_now(L, o, prev)
    assert (o.offset_ms, o.measured_at_ms, prev) == before
    with pytest.raises(AttributeError):
        prev.effective_ms = 1  # type: ignore[misc]


def test_module_reads_no_clock_database_or_network():
    tree = ast.parse(inspect.getsource(trusted_clock))
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported |= {a.name.split(".")[0] for a in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".")[0])
    assert imported <= {"dataclasses", "enum", "tradeplat"}
    assert {a.attr for a in ast.walk(tree) if isinstance(a, ast.Attribute)}.isdisjoint({"now", "time", "utcnow"})
    assert [n for n in ast.walk(tree) if isinstance(n, (ast.Global, ast.Nonlocal))] == []


# --- compatibility with normalize_batch: closed on BOTH clocks, nothing else ---

def run(open_ms, local, exchange):
    """Verdict for one hourly candle given both clocks, using only trusted_now's effective time."""
    o = off(exchange - local, local)
    now = ok(trusted_now(local, o)).effective_ms
    res = normalize_batch([candle(open_time_ms=open_ms, provider_close_time_ms=open_ms + HOUR - 1)], now)
    if res.accepted:
        return "closed"
    if res.rejected:
        assert res.rejected[0].reasons == (RejectReason.FUTURE_CANDLE,)
        return "future"
    assert res.forming_dropped == 1
    return "forming"


OPEN = 1_700_000_400_000 - (1_700_000_400_000 % HOUR)  # an hour-aligned open time
CLOSES = OPEN + HOUR + DEFAULT_SETTLE_MS  # the first instant at which the candle may be stored


@pytest.mark.parametrize("local_delta", [-10_000, -1, 0, 1, 10_000])
@pytest.mark.parametrize("exchange_delta", [-10_000, -1, 0, 1, 10_000])
def test_accepted_only_when_closed_on_both_clocks(local_delta, exchange_delta):
    local, exchange = CLOSES + local_delta, CLOSES + exchange_delta
    verdict = run(OPEN, local, exchange)
    closed_on_local, closed_on_exchange = local >= CLOSES, exchange >= CLOSES
    assert (verdict == "closed") == (closed_on_local and closed_on_exchange)
    # the same rule, stated through the existing function on each clock
    assert (verdict == "closed") == (
        closure_state(OPEN, TF.H1, local) is ClosureState.CLOSED
        and closure_state(OPEN, TF.H1, exchange) is ClosureState.CLOSED
    )


def test_exact_settlement_boundary_on_each_clock():
    assert run(OPEN, CLOSES, CLOSES) == "closed"
    assert run(OPEN, CLOSES - 1, CLOSES + 5_000) == "forming"  # local one ms short
    assert run(OPEN, CLOSES + 5_000, CLOSES - 1) == "forming"  # exchange one ms short


def test_a_candle_between_the_clocks_is_future_not_forming():
    # exchange 5 s behind local: a candle that opened 3 s ago on local's clock has not opened on the exchange's
    assert run(OPEN, OPEN + 3_000, OPEN - 2_000) == "future"


def test_untrusted_clock_leaves_no_time_to_pass_on():
    r = trusted_now(CLOSES, off(MAX_OFFSET_MS + 1, CLOSES))
    assert r is ClockRefusal.OFFSET_NOT_TRUSTED
    assert not isinstance(r, TrustedNow)
