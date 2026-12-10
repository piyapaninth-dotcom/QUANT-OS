"""M4.8: the append-only signal lifecycle. Signals come from the momentum fixture and Signal.revised()."""
import dataclasses

import pytest

from tests.test_analytics_mtf import H1
from tests.test_strategies_momentum import decide
from tradeplat.strategies import lifecycle as lc
from tradeplat.strategies.contract import Signal
from tradeplat.strategies.errors import LifecycleError
from tradeplat.strategies.lifecycle import EventKind as K
from tradeplat.strategies.lifecycle import (
    LifecycleEvent,
    LifecyclePolicy,
    Status,
    expire_due,
    invalidate,
    reduce_lifecycle,
    submit,
)

BASE = decide()
assert isinstance(BASE, Signal)
T0, EXP, HOUR = BASE.decision_time_ms, BASE.expires_at_ms, H1.duration_ms


def other(**changes) -> Signal:
    """A different logical signal in the same group (new decision candle) or another group/strategy."""
    return BASE.revised(**changes)


def push(log, signal, at, policy=None):
    return log + (submit(log, signal, at, policy or LifecyclePolicy()),)


def state(log, at, sid=BASE.signal_id):
    return next(s for s in reduce_lifecycle(log, at) if s.signal_id == sid)


def test_accept_then_identical_resubmission_is_a_duplicate():
    log = push((), BASE, T0)
    assert log[0].kind is K.ACCEPTED and log[0].expires_at_ms == EXP and log[0].sequence == 0
    log = push(log, BASE, T0 + 1)
    assert log[1].kind is K.SUPPRESSED_DUPLICATE and log[1].detail == "identical"
    s = state(log, T0 + 1)
    assert (s.status, s.revisions) == (Status.ACTIVE, 0)
    assert len(reduce_lifecycle(log, T0 + 1)) == 1  # no second accepted signal


def test_changed_content_is_a_revision_that_keeps_the_original_expiry():
    fixed = BASE.revised(confidence_score=0.5)
    assert fixed.signal_id == BASE.signal_id and fixed.content_fingerprint != BASE.content_fingerprint
    log = push((), BASE, T0)
    longer = BASE.revised(expires_at_ms=EXP + 5 * HOUR)
    log = push(log, longer, T0 + HOUR)
    assert log[1].kind is K.REVISED and log[1].expires_at_ms == EXP and "ignored" in log[1].detail
    s = state(log, T0 + HOUR)
    assert s.expires_at_ms == EXP and s.revisions == 1 and s.content_fingerprint == longer.content_fingerprint
    assert state(log, EXP).status is Status.EXPIRED  # the extended expiry never took effect
    log = push(log, fixed, T0 + HOUR)  # a second, different revision
    assert log[2].kind is K.REVISED and state(log, T0 + HOUR).revisions == 2


def test_revision_after_expiry_and_terminal_states_never_reopen():
    log = push((), BASE, T0)
    late = BASE.revised(confidence_score=0.5)
    log = push(log, late, EXP)  # at the boundary the signal is already expired
    assert log[1].kind is K.SUPPRESSED_DUPLICATE and log[1].detail == "terminal:expired"
    assert state(log, EXP + 10 * HOUR).status is Status.EXPIRED
    dead = push((), BASE, T0)
    dead += (invalidate(dead, BASE.signal_id, T0 + 1, T0, "stop hit"),)
    again = submit(dead, late, T0 + 2)
    assert again.kind is K.SUPPRESSED_DUPLICATE and again.detail == "terminal:invalidated"
    dead += (again,)
    assert state(dead, T0 + 2).status is Status.INVALIDATED and state(dead, T0 + 2).revisions == 0
    with pytest.raises(LifecycleError):
        invalidate(dead, BASE.signal_id, T0 + 3, T0, "again")


def test_expiry_boundary_equality_and_expire_due():
    log = push((), BASE, T0)
    assert state(log, EXP - 1).status is Status.ACTIVE
    assert state(log, EXP).status is Status.EXPIRED and state(log, EXP).terminal_at_ms == EXP
    assert expire_due(log, EXP - 1) == ()
    (ev,) = expire_due(log, EXP + 3)
    assert ev.kind is K.EXPIRED and ev.sequence == 1 and ev.event_time_ms == EXP + 3 and ev.expires_at_ms == EXP
    log += (ev,)
    assert state(log, EXP + 3).terminal_at_ms == EXP and expire_due(log, EXP + 9) == ()
    with pytest.raises(LifecycleError):
        submit((), BASE, EXP)  # a brand-new signal that is already expired


def test_invalidation_rules():
    log = push((), BASE, T0)
    with pytest.raises(LifecycleError):
        invalidate(log, BASE.signal_id, T0 + 1, T0 + 2, "uses the future")
    with pytest.raises(LifecycleError):
        invalidate(log, BASE.signal_id, EXP, EXP, "already expired")
    with pytest.raises(LifecycleError):
        invalidate(log, "unknown", T0 + 1, T0, "x")
    with pytest.raises(LifecycleError):
        invalidate(log, BASE.signal_id, T0 - 1, T0 - 1, "before the log")
    ev = invalidate(log, BASE.signal_id, T0 + 1, T0 + 1, "close below the stop")
    assert ev.kind is K.INVALIDATED and ev.evidence_available_at_ms == T0 + 1 and ev.detail == "close below the stop"
    s = state(log + (ev,), T0 + 1)
    assert s.status is Status.INVALIDATED and s.terminal_at_ms == T0 + 1


def test_cooldown_active_limit_and_independence():
    a = other(decision_candle_open_ms=BASE.decision_candle_open_ms + HOUR, decision_time_ms=T0 + HOUR,
              expires_at_ms=EXP + HOUR)
    log = push((), BASE, T0)
    log = push(log, a, T0 + HOUR)  # one active in the group already
    assert log[1].kind is K.SUPPRESSED_COOLDOWN and "1 active" in log[1].detail
    assert [s.signal_id for s in reduce_lifecycle(log, T0 + HOUR)] == [BASE.signal_id]
    wide = LifecyclePolicy(max_active=2)  # multiple active signals allowed
    log2 = push(push((), BASE, T0, wide), a, T0 + HOUR, wide)
    assert log2[1].kind is K.ACCEPTED and len(reduce_lifecycle(log2, T0 + HOUR)) == 2
    cool = LifecyclePolicy(cooldown_bars=5, max_active=5)
    log3 = push(push((), BASE, T0, cool), a, T0 + HOUR, cool)
    assert log3[1].kind is K.SUPPRESSED_COOLDOWN and "cooldown" in log3[1].detail
    late = other(decision_candle_open_ms=BASE.decision_candle_open_ms + 5 * HOUR, decision_time_ms=T0 + 5 * HOUR,
                 expires_at_ms=T0 + 9 * HOUR)
    assert push(log3, late, T0 + 5 * HOUR, cool)[-1].kind is K.ACCEPTED
    sibling = other(strategy_id="other_strategy")  # a different strategy is independent
    assert sibling.strategy_id != BASE.strategy_id
    assert push(log, sibling, T0 + HOUR)[-1].kind is K.ACCEPTED
    assert push(log, other(symbol="ETHUSDT"), T0 + HOUR)[-1].kind is K.ACCEPTED
    after_expiry = other(decision_candle_open_ms=BASE.decision_candle_open_ms + 4 * HOUR,
                         decision_time_ms=T0 + 4 * HOUR, expires_at_ms=EXP + 5 * HOUR)
    assert push(log, after_expiry, T0 + 4 * HOUR)[-1].kind is K.ACCEPTED  # the first one expired: the slot is free


def test_submission_time_rules_and_policy_validation():
    log = push((), BASE, T0)
    with pytest.raises(LifecycleError):
        submit(log, BASE, T0 - 1)  # before the log's last event
    with pytest.raises(LifecycleError):
        submit((), BASE, T0 - 1)  # before its own decision time
    for bad in (dict(cooldown_bars=-1), dict(max_active=0), dict(max_active=True), dict(cooldown_bars=1.5)):
        with pytest.raises(LifecycleError):
            LifecyclePolicy(**bad)


REV = BASE.revised(confidence_score=0.5)  # same logical decision, changed content


def ev(seq, kind, at, sig=BASE, *, exp=None, **kw):
    payload = sig if kind in (K.ACCEPTED, K.REVISED) else None
    return LifecycleEvent(seq, kind, sig.signal_id, sig.strategy_id, sig.exchange, sig.symbol, sig.timeframe, at,
                          sig.content_fingerprint, sig.expires_at_ms if exp is None else exp, signal=payload, **kw)


def test_invalid_sequences_are_rejected():
    acc = ev(0, K.ACCEPTED, T0)
    later = BASE.revised(decision_time_ms=T0 + HOUR)  # a newer reading of the same decision
    bad = [
        (acc, ev(1, K.ACCEPTED, T0 + 1)),  # accepted twice
        (ev(0, K.REVISED, T0, REV),),  # revision of an unknown id
        (ev(0, K.EXPIRED, T0),),
        (acc, ev(1, K.REVISED, T0 + 1, REV, exp=EXP + HOUR)),  # revision extends expiry
        (acc, ev(1, K.REVISED, T0 + 1, BASE)),  # revision without a content change
        (acc, ev(1, K.REVISED, EXP, REV)),  # revision at the expiry boundary
        (acc, ev(1, K.EXPIRED, EXP - 1)),  # expired too early
        (acc, ev(2, K.REVISED, T0 + 1, REV)),  # sequence gap
        (ev(0, K.ACCEPTED, T0 + HOUR), ev(1, K.REVISED, T0 + 1, REV)),  # time goes backwards
        (acc, ev(1, K.INVALIDATED, T0 + 5, evidence_available_at_ms=T0 + 5), ev(2, K.REVISED, T0 + 6, REV)),
        (acc, ev(1, K.SUPPRESSED_DUPLICATE, T0 + 1, other(symbol="ETHUSDT"))),  # duplicate of a never accepted id
        (ev(0, K.ACCEPTED, T0 + HOUR, later), ev(1, K.REVISED, T0 + 2 * HOUR, BASE)),  # revision older than its base
    ]
    for events in bad:
        with pytest.raises(LifecycleError):
            reduce_lifecycle(events, 10 * EXP)
        with pytest.raises(LifecycleError):
            lc.validate_log(events)
    with pytest.raises(LifecycleError):
        reduce_lifecycle((acc,), -1)
    with pytest.raises(LifecycleError):
        reduce_lifecycle(("nope",), 5)  # type: ignore[arg-type]
    for kw in (dict(kind=K.INVALIDATED), dict(kind=K.INVALIDATED, evidence_available_at_ms=T0 + 11),
               dict(kind=K.EXPIRED, evidence_available_at_ms=1), dict(kind=K.ACCEPTED, at=-1)):
        args = dict(kind=K.ACCEPTED, at=T0 + 10) | kw
        with pytest.raises(LifecycleError):
            ev(0, args.pop("kind"), args.pop("at"), **args)
    with pytest.raises(LifecycleError):
        LifecycleEvent(True, K.EXPIRED, "s", "st", "ex", "SYM", H1, 1, "f", 5)  # type: ignore[arg-type]


def test_revision_payload_is_verified_not_trusted():
    # an event can only carry the payload that matches its own id, fingerprint, group and time
    with pytest.raises(LifecycleError):
        LifecycleEvent(0, K.ACCEPTED, "wrong-id", BASE.strategy_id, BASE.exchange, BASE.symbol, BASE.timeframe, T0,
                       BASE.content_fingerprint, EXP, signal=BASE)
    with pytest.raises(LifecycleError):
        LifecycleEvent(0, K.ACCEPTED, BASE.signal_id, BASE.strategy_id, BASE.exchange, BASE.symbol, BASE.timeframe,
                       T0, "forged-fingerprint", EXP, signal=BASE)  # caller-supplied fingerprint is not trusted
    with pytest.raises(LifecycleError):
        LifecycleEvent(0, K.ACCEPTED, BASE.signal_id, "other_strategy", BASE.exchange, BASE.symbol, BASE.timeframe,
                       T0, BASE.content_fingerprint, EXP, signal=BASE)  # strategy changed
    with pytest.raises(LifecycleError):
        LifecycleEvent(0, K.ACCEPTED, BASE.signal_id, BASE.strategy_id, "OTHER", BASE.symbol, BASE.timeframe,
                       T0, BASE.content_fingerprint, EXP, signal=BASE)  # exchange changed
    with pytest.raises(LifecycleError):  # an ACCEPTED event with no payload, and a payload on the wrong kind
        LifecycleEvent(0, K.ACCEPTED, BASE.signal_id, *lc_group(BASE), T0, BASE.content_fingerprint, EXP)
    with pytest.raises(LifecycleError):
        LifecycleEvent(0, K.EXPIRED, BASE.signal_id, *lc_group(BASE), EXP, None, EXP, signal=BASE)
    with pytest.raises(LifecycleError):  # recorded before the signal's own decision time (future decision/evidence)
        ev(0, K.ACCEPTED, T0 - 1)
    future = BASE.revised(decision_time_ms=T0 + 2 * HOUR)
    with pytest.raises(LifecycleError):
        ev(1, K.REVISED, T0 + HOUR, future)  # revision with a decision time later than the revision event
    with pytest.raises(LifecycleError):
        submit(push((), BASE, T0), future, T0 + HOUR)
    # tampering AFTER construction (a forged payload) is caught again by the replay
    forged = BASE.revised(confidence_score=0.4)
    event = ev(1, K.REVISED, T0 + 1, forged)
    object.__setattr__(forged, "stop_loss", forged.stop_loss - 1)
    with pytest.raises(LifecycleError):
        reduce_lifecycle((ev(0, K.ACCEPTED, T0), event), T0 + 5)
    # a revision cannot change the logical setup: another logical key is another signal_id
    keyed = BASE.revised(logical_key="breakout:up:1:2:3.0")
    assert keyed.signal_id != BASE.signal_id
    with pytest.raises(LifecycleError):
        ev(1, K.REVISED, T0 + 1, keyed).__class__(1, K.REVISED, BASE.signal_id, *lc_group(BASE), T0 + 1,
                                                   keyed.content_fingerprint, EXP, signal=keyed)


def lc_group(sig):
    return sig.strategy_id, sig.exchange, sig.symbol, sig.timeframe


def test_suppressions_are_audit_only():
    a = other(decision_candle_open_ms=BASE.decision_candle_open_ms + HOUR, decision_time_ms=T0 + HOUR,
              expires_at_ms=T0 + 9 * HOUR)
    cool = LifecyclePolicy(cooldown_bars=5)
    clean = push((), BASE, T0, cool)
    noisy = clean
    for at in (T0 + HOUR, T0 + 2 * HOUR, EXP, EXP + HOUR, EXP + 2 * HOUR):  # across the expiry boundary
        noisy = push(noisy, BASE, at, cool)  # duplicate (identical), or terminal-duplicate after expiry
    cooled = push(clean, a, T0 + HOUR, cool)
    assert cooled[-1].kind is K.SUPPRESSED_COOLDOWN
    for at in (T0, T0 + HOUR, T0 + 2 * HOUR, T0 + 4 * HOUR, EXP - 1, EXP, EXP + HOUR):
        assert reduce_lifecycle(noisy, at) == reduce_lifecycle(clean, at)
        assert reduce_lifecycle(cooled, at) == reduce_lifecycle(clean, at)  # same states, suppression or not
    assert sum(e.kind is K.SUPPRESSED_DUPLICATE for e in noisy) == 5
    assert all(e.kind in (K.ACCEPTED, K.SUPPRESSED_DUPLICATE) for e in noisy)
    # the cooldown is measured from the ACCEPTANCE: suppressions and later duplicates do not restart it
    spam = cooled
    for at in (T0 + 2 * HOUR, T0 + 3 * HOUR, T0 + 4 * HOUR):
        spam = push(spam, a, at, cool)
    assert [e.kind for e in spam[1:]] == [K.SUPPRESSED_COOLDOWN] * 4
    assert push(spam, a, T0 + 5 * HOUR, cool)[-1].kind is K.ACCEPTED
    # a repeated suppression neither resurrects nor extends an expired signal
    assert state(noisy, EXP + HOUR).status is Status.EXPIRED and state(noisy, EXP + HOUR).terminal_at_ms == EXP
    assert state(noisy, T0 + 4 * HOUR).expires_at_ms == EXP and state(noisy, T0 + 4 * HOUR).revisions == 0


def test_visible_prefix_replay_ignores_malformed_future_events():
    acc = ev(0, K.ACCEPTED, T0)
    ok = (acc, ev(1, K.REVISED, T0 + HOUR, REV))
    gap = ev(5, K.EXPIRED, T0 + 8 * HOUR)  # a malformed event from the future: sequence gap
    cases = [ok + (gap,), ok + (ev(2, K.REVISED, T0 + 9 * HOUR, REV),)]  # also an invalid transition (revised twice)
    for log in cases:
        assert reduce_lifecycle(log, T0 + 2 * HOUR) == reduce_lifecycle(ok, T0 + 2 * HOUR)
        with pytest.raises(LifecycleError):
            lc.validate_log(log)  # the full-log integrity check still reports it
    with pytest.raises(LifecycleError):  # an entry with no readable time cannot be proven to be in the future: rejected
        reduce_lifecycle(ok + ("garbage",), T0 + 2 * HOUR)
    with pytest.raises(LifecycleError):
        reduce_lifecycle(cases[0], T0 + 9 * HOUR)  # once visible, malformed means rejected
    with pytest.raises(LifecycleError):
        reduce_lifecycle((acc, "garbage", gap), T0 + 2 * HOUR)  # malformed VISIBLE entry
    with pytest.raises(LifecycleError):
        reduce_lifecycle((acc, ev(2, K.REVISED, T0 + HOUR, REV)), T0 + 2 * HOUR)  # malformed visible sequence
    lc.validate_log(ok)


def test_future_ordering_violations():
    late = ev(1, K.REVISED, T0 + 9 * HOUR, REV)
    early = ev(2, K.EXPIRED, EXP)  # dated earlier than the event before it
    log = (ev(0, K.ACCEPTED, T0), late, early)
    assert reduce_lifecycle(log, T0 + 2 * HOUR) == reduce_lifecycle(log[:1], T0 + 2 * HOUR)  # invisible tail
    assert reduce_lifecycle(log, EXP - 1) == reduce_lifecycle(log[:1], EXP - 1)
    with pytest.raises(LifecycleError):
        lc.validate_log(log)
    with pytest.raises(LifecycleError):
        reduce_lifecycle(log, T0 + 20 * HOUR)
    with pytest.raises(LifecycleError):
        submit(log, other(symbol="ETHUSDT"), T0 + 20 * HOUR)  # writers refuse a log that fails integrity


def test_replay_prefix_invariance_future_poisoning_and_determinism():
    a = other(decision_candle_open_ms=BASE.decision_candle_open_ms + 6 * HOUR, decision_time_ms=T0 + 6 * HOUR,
              expires_at_ms=T0 + 9 * HOUR)
    log = push((), BASE, T0)
    log = push(log, BASE.revised(expires_at_ms=EXP + HOUR), T0 + HOUR)
    log += expire_due(log, EXP)
    log = push(log, a, T0 + 6 * HOUR)
    for at in range(T0, T0 + 10 * HOUR, HOUR // 2):
        visible = tuple(e for e in log if e.event_time_ms <= at)
        assert reduce_lifecycle(log, at) == reduce_lifecycle(visible, at) == reduce_lifecycle(log, at)
    assert reduce_lifecycle(log, T0 - 1) == ()
    poisoned = log + (ev(len(log), K.INVALIDATED, T0 + 99 * HOUR, evidence_available_at_ms=1),)
    assert reduce_lifecycle(poisoned, T0 + 6 * HOUR) == reduce_lifecycle(log, T0 + 6 * HOUR)
    assert [s.signal_id for s in reduce_lifecycle(log, T0 + 7 * HOUR)] == [BASE.signal_id, a.signal_id]
    with pytest.raises(dataclasses.FrozenInstanceError):
        log[0].kind = K.EXPIRED  # type: ignore[misc]
    with pytest.raises(dataclasses.FrozenInstanceError):
        reduce_lifecycle(log, T0)[0].status = Status.EXPIRED  # type: ignore[misc]


def test_no_execution_authority_and_purity():
    names = {n.lower() for n in dir(lc) if not n.startswith("_")} - {"replace"}
    assert not {n for n in names if any(w in n for w in ("order", "execute", "broker", "trade", "place"))}
    src = open(lc.__file__, encoding="utf-8").read()
    for banned in ("import time", "datetime", "import random", "sqlalchemy", "requests", "httpx", "os.environ"):
        assert banned not in src


def test_writers_refuse_a_corrupt_log_and_an_older_revision():
    log = (ev(0, K.ACCEPTED, T0), ev(1, K.REVISED, T0 + 9 * HOUR, REV), ev(2, K.EXPIRED, EXP))  # unsorted: corrupt
    with pytest.raises(LifecycleError):
        submit(log, other(symbol="ETHUSDT"), EXP + 1)
    with pytest.raises(LifecycleError):
        invalidate(log, BASE.signal_id, EXP + 1, EXP + 1, "x")
    with pytest.raises(LifecycleError):
        expire_due(log, EXP + 1)
    newer = BASE.revised(decision_time_ms=T0 + HOUR)  # the same decision, read one candle later
    accepted = push((), newer, T0 + HOUR)
    with pytest.raises(LifecycleError):
        submit(accepted, BASE, T0 + 2 * HOUR)  # a revision cannot go back to an older reading
