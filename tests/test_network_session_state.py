"""The pure session lifecycle state machine (M2-C8f-C-C-B-B). No threads, no sleeps, no I/O: every property is proved
over the set of ALL reachable states, found by breadth-first search over every transition and every argument."""
import ast
import dataclasses
from collections import deque
from pathlib import Path

import pytest

from tradeplat.market_data import network_session_state as ns
from tradeplat.market_data.network_session_state import (
    AdmissionRefusal,
    BreakReason,
    CleanupDecision,
    SessionPhase,
    SessionState,
    begin_request,
    classify_exception,
    complete_request,
    mark_broken,
    merge_outcome,
    new_state,
    request_close,
)
from tradeplat.market_data.providers.base import GateOutcome, ProviderError, ProviderGateUnavailable

SOURCE = Path(ns.__file__)
S, F, U = GateOutcome.SUCCESS, GateOutcome.FAILED, GateOutcome.UNKNOWN
P = SessionPhase
GOT = {"response_received": True}


# ---------- exploring every reachable state ----------

def moves(state: SessionState):
    """Every transition from a state, as (label, new_state, claimed). Every argument combination is tried."""
    s, a = begin_request(state)
    yield "begin", s, False, a
    for outcome in GateOutcome:
        for reason in (None, *BreakReason):
            for received in (False, True):
                if received and outcome is GateOutcome.FAILED:
                    continue  # a failed request cannot have received a response: that combination raises
                s, c = complete_request(state, outcome, reason, response_received=received)
                yield f"complete {outcome.value} {reason} received={received}", s, c.cleanup.claimed, c
    s, d = request_close(state)
    yield "close", s, d.claimed, d
    for reason in BreakReason:
        s, d = mark_broken(state, reason)
        yield f"break {reason.value}", s, d.claimed, d


def explore():
    start = new_state()
    seen = {start: ()}
    queue = deque([start])
    claims: dict[SessionState, int] = {start: 0}  # the most claims on any path that reaches a state
    edges = []
    while queue:
        state = queue.popleft()
        for label, nxt, claimed, result in moves(state):
            edges.append((state, label, nxt, claimed, result))
            total = claims[state] + (1 if claimed else 0)
            if nxt not in seen:
                seen[nxt] = (*seen[state], label)
                claims[nxt] = total
                queue.append(nxt)
            else:
                claims[nxt] = max(claims[nxt], total)
    return seen, edges, claims


STATES, EDGES, CLAIMS = explore()


def test_the_reachable_state_space_is_small_and_known():
    assert 8 <= len(STATES) <= 60  # a runaway or a collapsed model would fall outside this
    assert {s.phase for s in STATES} == set(SessionPhase)


def test_the_state_invariants_hold_in_every_reachable_state():
    for st in STATES:
        terminal = st.phase in (P.CLOSED, P.BROKEN)
        assert not (st.phase is P.NEW and (st.busy or st.aggregate is not None)), st
        assert not (st.phase is P.CLOSING and not st.busy), st  # CLOSING exists only while a request runs
        assert not (st.phase is P.CLOSED and st.busy), st
        assert (st.phase is P.BROKEN) == (st.broken_reason is not None), st
        assert not (st.cleanup_claimed and (st.busy or not terminal)), st
        assert st.cleanup_claimed or st.busy or not terminal, st  # idle and ended means cleanup was claimed
        assert dataclasses.is_dataclass(st) and not hasattr(st, "__dict__")


def test_cleanup_is_claimed_at_most_once_on_every_path():
    assert max(CLAIMS.values()) == 1
    for st in STATES:
        assert (CLAIMS[st] == 1) == st.cleanup_claimed, st  # a claim happened exactly when the flag says so


def test_no_claim_is_ever_made_while_a_request_runs_or_twice():
    for st, label, nxt, claimed, _ in EDGES:
        if claimed:
            assert not nxt.busy and not st.cleanup_claimed and nxt.cleanup_claimed, (st, label)


def test_a_refused_transition_returns_the_very_same_state_object():
    for st in STATES:
        s, a = begin_request(st)
        if not a.admitted:
            assert s is st
        for outcome in GateOutcome:
            s, c = complete_request(st, outcome)
            if not c.accepted:
                assert s is st and not c.cleanup.claimed and not c.result_deliverable
        for reason in BreakReason:
            s, d = mark_broken(st, reason)
            if st.phase in (P.CLOSED, P.BROKEN):
                assert s is st and not d.claimed
        s, d = request_close(st)
        if st.phase in (P.CLOSING, P.CLOSED, P.BROKEN):
            assert s is st and not d.claimed


def test_closed_and_broken_are_phase_absorbing_and_cannot_be_revived():
    for st, label, nxt, _, _ in EDGES:
        if st.phase is P.CLOSED:
            assert nxt is st, label
        if st.phase is P.BROKEN:
            assert nxt.phase is P.BROKEN and nxt.broken_reason is st.broken_reason, label  # the first reason stands
        if st.phase is P.CLOSING:
            assert nxt.phase in (P.CLOSING, P.CLOSED, P.BROKEN), label


def test_no_request_is_admitted_after_termination_and_none_while_one_runs():
    for st in STATES:
        s, a = begin_request(st)
        if st.phase in (P.CLOSING, P.CLOSED, P.BROKEN):
            assert not a.admitted and a.refusal is AdmissionRefusal.TERMINAL and s is st
        elif st.busy:
            assert not a.admitted and a.refusal is AdmissionRefusal.BUSY and s is st
        else:
            assert a.admitted and a.refusal is None and s.busy and s.phase is P.ACTIVE


def test_a_response_is_deliverable_only_if_one_was_received_and_nothing_ended_the_session_meanwhile():
    for st, label, nxt, _, result in EDGES:
        if label.startswith("complete") and result.accepted:
            if result.result_deliverable:
                assert st.phase is P.ACTIVE and st.busy and nxt.phase is P.ACTIVE and "FAILED" not in label
                assert "None" in label and "received=True" in label  # no break reason, and a response was read
            if st.phase in (P.CLOSING, P.BROKEN) or "received=False" in label:
                assert not result.result_deliverable


def test_nothing_changes_the_aggregate_except_a_completion_and_it_only_moves_up():
    order = {None: 0, S: 1, F: 2, U: 3}
    for st, label, nxt, _, _ in EDGES:
        if not label.startswith("complete") or not st.busy:
            assert nxt.aggregate == st.aggregate, label
        else:
            assert order[nxt.aggregate] >= order[st.aggregate], label


def test_every_state_can_reach_a_terminal_idle_state():
    graph: dict = {}
    for st, _, nxt, _, _ in EDGES:
        graph.setdefault(st, set()).add(nxt)
    for st in STATES:
        seen, queue = {st}, deque([st])
        while queue:
            for nxt in graph.get(queue.popleft(), ()):
                if nxt not in seen:
                    seen.add(nxt)
                    queue.append(nxt)
        assert any(s.phase in (P.CLOSED, P.BROKEN) and not s.busy and s.cleanup_claimed for s in seen), st


# ---------- the named lifecycles ----------

def run(*steps):
    """Run a script of ('begin',) ('done', outcome[, reason]) ('close',) ('break', reason); return state and results."""
    state, results = new_state(), []
    for step in steps:
        kind = step[0]
        if kind == "begin":
            state, r = begin_request(state)
        elif kind == "done":  # an optional trailing dict carries keyword arguments
            state, r = complete_request(state, *[a for a in step[1:] if not isinstance(a, dict)],
                                        **{k: v for a in step[1:] if isinstance(a, dict) for k, v in a.items()})
        elif kind == "close":
            state, r = request_close(state)
        else:
            state, r = mark_broken(state, step[1])
        results.append(r)
    return state, results


def test_close_before_the_first_request_claims_cleanup_at_once_and_proposes_unknown():
    state, (decision,) = run(("close",))
    assert state.phase is P.CLOSED and state.cleanup_claimed and not state.busy
    assert decision == CleanupDecision(True, False, None, False, U)  # an unused session never invents a success


def test_close_during_a_request_defers_cleanup_to_the_last_one_out():
    state, (_, closed, done) = run(("begin",), ("close",), ("done", S))
    assert not closed.claimed and closed.request_active  # nothing to end yet
    assert done.accepted and not done.result_deliverable  # the success is withheld
    assert done.cleanup == CleanupDecision(True, False, S, False, S)
    assert state.phase is P.CLOSED and state.cleanup_claimed


def test_a_repeated_close_never_claims_twice():
    state, results = run(("begin",), ("close",), ("close",), ("done", F), ("close",), ("close",))
    claims = [getattr(r, "claimed", None) or getattr(getattr(r, "cleanup", None), "claimed", False) for r in results]
    assert claims.count(True) == 1 and state.phase is P.CLOSED


def test_a_request_that_completes_while_open_stays_open_and_delivers():
    st2, res = run(("begin",), ("done", S, None, GOT))
    assert st2.phase is P.ACTIVE and not st2.busy and not st2.cleanup_claimed
    assert res[1].accepted and res[1].result_deliverable and not res[1].cleanup.claimed
    st3, res3 = run(("begin",), ("done", S, None, GOT), ("begin",), ("done", S, None, GOT))
    assert st3.aggregate is S and res3[3].result_deliverable


def test_delivery_and_the_proposed_outcome_are_separate_a_response_can_arrive_with_an_unknown_outcome():
    state, (_, done) = run(("begin",), ("done", U, None, GOT))
    assert done.result_deliverable and state.aggregate is U and state.phase is P.ACTIVE and not state.cleanup_claimed
    closed, (_, close, done) = run(("begin",), ("close",), ("done", U, None, GOT))
    assert not done.result_deliverable and done.cleanup == CleanupDecision(True, False, U, False, U)  # close won
    broken, (_, __, done) = run(("begin",), ("break", BreakReason.GATE_ENDED), ("done", U, None, GOT))
    assert not done.result_deliverable and done.cleanup.release_forbidden and broken.phase is P.BROKEN
    _, (_, done) = run(("begin",), ("done", U, BreakReason.GATE_ENDED, GOT))
    assert not done.result_deliverable  # a response was read but the gate ended with it: withheld
    for outcome in (S, U):
        _, (_, done) = run(("begin",), ("done", outcome))  # no response was received: never deliverable
        assert not done.result_deliverable


def test_a_failed_request_cannot_claim_a_response_and_the_flag_must_be_a_bool():
    busy, _ = begin_request(new_state())
    for bad in (None, 1, "yes", 0):
        with pytest.raises(ValueError):
            complete_request(busy, S, None, response_received=bad)  # type: ignore[arg-type]
    for reason in (None, BreakReason.CANCELLED):
        with pytest.raises(ValueError):
            complete_request(busy, F, reason, response_received=True)
    assert busy.busy and busy.aggregate is None


def test_broken_while_idle_claims_cleanup_and_forbids_release():
    for reason in BreakReason:
        state, (decision,) = run(("break", reason))
        assert state.phase is P.BROKEN and state.broken_reason is reason and state.cleanup_claimed
        assert decision == CleanupDecision(True, False, None, True, U)


def test_broken_while_busy_defers_cleanup_and_the_request_can_still_complete():
    state, (_, broken, done) = run(("begin",), ("break", BreakReason.UNKNOWN_COMMIT), ("done", F))
    assert state.phase is P.BROKEN and state.broken_reason is BreakReason.UNKNOWN_COMMIT  # ACTIVE/busy -> BROKEN/busy
    assert not broken.claimed and broken.request_active and broken.release_forbidden
    assert done.accepted and not done.result_deliverable  # BROKEN/busy -> BROKEN/idle + cleanup claimed, once
    assert done.cleanup == CleanupDecision(True, False, F, True, U) and state.cleanup_claimed and not state.busy


def test_a_broken_session_never_proposes_a_release_even_after_only_successes():
    state, results = run(("begin",), ("done", S), ("begin",), ("break", BreakReason.GATE_ENDED), ("done", S))
    cleanup = results[-1].cleanup
    assert cleanup.release_forbidden and cleanup.finish_outcome is U and cleanup.aggregate is S


def test_unknown_commit_is_a_break_reason_and_not_an_outcome():
    assert "UNKNOWN_COMMIT" not in GateOutcome.__members__ and "UNKNOWN_COMMIT" in BreakReason.__members__
    state, _ = run(("begin",), ("done", U, BreakReason.UNKNOWN_COMMIT))
    assert state.phase is P.BROKEN and state.aggregate is U and state.cleanup_claimed
    after, admission = begin_request(state)
    assert after is state and admission.refusal is AdmissionRefusal.TERMINAL  # never retried, never reopened


def test_a_break_reported_with_the_completion_claims_cleanup_in_the_same_transition():
    state, (_, done) = run(("begin",), ("done", U, BreakReason.CANCELLED))
    assert done.cleanup.claimed and done.cleanup.release_forbidden and not done.result_deliverable
    assert state.phase is P.BROKEN and state.broken_reason is BreakReason.CANCELLED


def test_close_then_break_during_a_request_ends_broken_not_closed():
    state, (_, __, broken, done) = run(("begin",), ("close",), ("break", BreakReason.GATE_ENDED), ("done", S))
    assert not broken.claimed and state.phase is P.BROKEN and done.cleanup.release_forbidden


def test_a_break_after_close_cannot_reopen_or_reclaim():
    state, results = run(("close",), ("break", BreakReason.INTERNAL_ERROR))
    assert state.phase is P.CLOSED and not results[1].claimed and state.broken_reason is None


def test_the_first_break_reason_stands():
    state, _ = run(("break", BreakReason.UNKNOWN_COMMIT), ("break", BreakReason.CANCELLED))
    assert state.broken_reason is BreakReason.UNKNOWN_COMMIT


def test_a_duplicate_completion_is_refused_and_changes_nothing():
    state, (_, first, second) = run(("begin",), ("done", S), ("done", F))
    assert first.accepted and not second.accepted and state.aggregate is S


def test_a_completion_with_no_request_is_refused():
    state, (result,) = run(("done", S))
    assert state == new_state() and not result.accepted and not result.cleanup.claimed


@pytest.mark.parametrize("bad", ["SUCCESS", None, 1, True, object()])
def test_an_invalid_outcome_or_reason_raises_and_changes_nothing(bad):
    busy, _ = begin_request(new_state())
    with pytest.raises(ValueError):
        complete_request(busy, bad)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        complete_request(busy, S, bad if bad is not None else "x")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        mark_broken(busy, bad)  # type: ignore[arg-type]
    assert busy.busy and busy.aggregate is None


def test_a_state_that_is_not_possible_cannot_be_built():
    for kwargs in ({"phase": P.NEW, "busy": True}, {"phase": P.CLOSING}, {"phase": P.CLOSED, "busy": True},
                   {"phase": P.BROKEN}, {"phase": P.ACTIVE, "broken_reason": BreakReason.CANCELLED},
                   {"phase": P.ACTIVE, "cleanup_claimed": True}, {"phase": P.CLOSED}, {"phase": "ACTIVE"},
                   {"phase": P.ACTIVE, "busy": 1}, {"phase": P.ACTIVE, "aggregate": "UNKNOWN"},
                   {"phase": P.NEW, "aggregate": S}):
        with pytest.raises(ValueError):
            SessionState(**kwargs)  # type: ignore[arg-type]


# ---------- outcomes and exceptions ----------

def test_the_outcome_merge_table_is_complete():
    table = {(None, S): S, (None, F): F, (None, U): U, (S, S): S, (S, F): F, (S, U): U, (F, S): F, (F, F): F,
             (F, U): U, (U, S): U, (U, F): U, (U, U): U}
    for (previous, current), expected in table.items():
        assert merge_outcome(previous, current) is expected
    for bad in ("SUCCESS", None, 1):
        with pytest.raises(ValueError):
            merge_outcome(S, bad)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        merge_outcome("x", S)  # type: ignore[arg-type]


@pytest.mark.parametrize("exc, expected", [
    (ProviderError("m", request_sent=False), (F, None)),
    (ProviderError("m", request_sent=True), (F, None)),
    (ProviderError("m", request_sent=None), (U, None)),
    (ProviderGateUnavailable("m", request_sent=False), (F, None)),  # classification only: the gate decides if it ended
    (RuntimeError("x"), (U, BreakReason.INTERNAL_ERROR)),
    (ValueError("x"), (U, BreakReason.INTERNAL_ERROR)),
    (KeyboardInterrupt(), (U, BreakReason.CANCELLED)),
    (SystemExit(1), (U, BreakReason.CANCELLED)),
    (GeneratorExit(), (U, BreakReason.CANCELLED)),
])
def test_exception_classification(exc, expected):
    assert classify_exception(exc) == expected


def test_classification_does_not_touch_or_rewrap_the_exception():
    exc = ProviderError("m", request_sent=None)
    before = (exc.args, exc.request_sent, exc.__traceback__, exc.__cause__)
    classify_exception(exc)
    assert (exc.args, exc.request_sent, exc.__traceback__, exc.__cause__) == before


@pytest.mark.parametrize("bad", [None, "boom", 1, object(), RuntimeError])
def test_classifying_a_non_exception_raises(bad):
    with pytest.raises(ValueError):
        classify_exception(bad)  # type: ignore[arg-type]


# ---------- immutability and purity of the module ----------

def test_every_type_is_frozen_slotted_and_holds_no_container_or_callable():
    for state in list(STATES)[:5]:
        with pytest.raises(dataclasses.FrozenInstanceError):
            state.busy = True  # type: ignore[misc]
        with pytest.raises((AttributeError, TypeError)):
            state.extra = 1  # type: ignore[attr-defined]
    for cls in (SessionState, ns.Admission, ns.Completion, CleanupDecision):
        assert dataclasses.is_dataclass(cls) and "__slots__" in vars(cls)
        for field in dataclasses.fields(cls):
            assert "list" not in str(field.type) and "dict" not in str(field.type) and "Callable" not in str(field.type)


def test_the_module_imports_only_the_standard_library_and_the_provider_base():
    imported: set[str] = set()
    for node in ast.walk(ast.parse(SOURCE.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            imported |= {a.name for a in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module)
    assert imported == {"dataclasses", "enum", "tradeplat.market_data.providers.base"}


def test_the_module_code_has_no_io_clock_lock_thread_or_wait():
    tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
    for node in ast.walk(tree):  # docstrings explain what is absent, so only code is scanned
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef)) and ast.get_docstring(node):
            node.body = node.body[1:] or [ast.Pass()]
    code = ast.unparse(tree).lower()
    for needle in ("ht" + "tpx", "sql" + "alchemy", "soc" + "ket", "thre" + "ading", "tim" + "e.", "sle" + "ep",
                   "lo" + "ck(", "open(", "os.", "random", "uuid", "env" + "iron", "print(", "logging", "engine",
                   "transport", "capabilityrequestgate", "bindingseal"):
        assert needle not in code, needle


def test_importing_the_module_opens_no_socket_and_loads_no_database_or_http_library():
    import subprocess
    import sys

    from tradeplat.core.config import ROOT
    code = (
        "import sys\n"
        f"sys.path.insert(0, {str(ROOT)!r})\n"
        "import socket\n"
        "def refuse(*a, **k):\n    raise SystemExit('network used')\n"
        "socket.socket.connect = refuse\nsocket.getaddrinfo = refuse\n"
        "import tradeplat.market_data.network_session_state\n"
        "print(sorted(m for m in ('httpx', 'sqlalchemy', 'psycopg') if m in sys.modules))\n")
    done = subprocess.run([sys.executable, "-I", "-c", code], cwd=ROOT, capture_output=True,  # noqa: S603
                          text=True, timeout=60, check=False)
    assert done.returncode == 0 and done.stdout.strip() == "[]", (done.stdout, done.stderr[-300:])
