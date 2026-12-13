# ruff: noqa: F811
"""The scoped session under PostgreSQL faults and outages (M2-C8f-D-C-B). Test-only: tradeplat is unchanged.

Part 1 is offline: it proves the fault helpers on SQLite and checks this file's hygiene. Part 2 builds NetworkSession
objects through _open_mock_session with a real Engine, the real gate and an httpx.MockTransport, then breaks COMMIT,
takes locks, or removes the database. It uses the guarded disposable PostgreSQL fixture, so it is skipped locally
without TEST_POSTGRES_URL: a local run does NOT show it to pass. Nothing here touches a network.

Where the truth is read. The session's own engine is the one that is faulted. Every persisted fact is read through a
SECOND engine (the `observer` fixture) that is never instrumented, so an exception or an acknowledgement is never
taken as proof of what the database holds.

Provenance of the nontrivial expectations (the tags are used in the comments below):
  CI-PROVEN  an existing gate test that passed on PostgreSQL in CI asserts the same fact at gate level
  SOURCE     read from the production source, not yet run on PostgreSQL
  ASSUMED    neither; named in the report so a reviewer can check it first
"""
from contextlib import ExitStack, contextmanager
from pathlib import Path
from unittest import mock

import httpx
import pytest
from sqlalchemy import create_engine, event, text
from sqlalchemy.exc import OperationalError

from tests.test_network_authorization_repository import sql
from tests.test_network_deployment_concurrency import hold
from tests.test_network_policy_repository import Driver
from tests.test_network_request_gate import (  # noqa: F401  (engine is a fixture)
    PATH,
    engine,
    marker,
    others,
    prepare,
)
from tests.test_network_request_gate_concurrency import LIMITS, limits
from tests.test_network_request_gate_record import restriction
from tests.test_network_session_postgres import clean, expire, get, opened
from tradeplat.market_data.network_request_gate import CapabilityGateRefused, GateFinishStatus
from tradeplat.market_data.network_session import SessionClosed
from tradeplat.market_data.network_session_state import BreakReason, SessionPhase
from tradeplat.market_data.providers.base import ProviderError, ProviderGateUnavailable, RateLimited

S = GateFinishStatus
SPOT = "binance_spot"
MODELS = pytest.mark.parametrize("model", ["before", "ack_lost"])


# ======================= the fault helpers =======================

@contextmanager
def nth_commit(engine, n, model):
    """Fail the n-th COMMIT on this engine, once. model 'before': COMMIT fails and nothing is saved. model 'ack_lost':
    COMMIT succeeds on the server and the acknowledgement is lost. n None only counts. Yields the list of commit
    attempts seen so far (one entry per attempt, whether or not it was failed). The listener or patch is always
    removed. Never give it the observation engine."""
    if model not in ("before", "ack_lost"):
        raise ValueError(model)
    seen: list[int] = []

    def lost() -> OperationalError:
        return OperationalError("COMMIT", {}, Driver(None, "connection lost"))

    if model == "before":
        def count(_conn):
            seen.append(1)
            if n is not None and len(seen) == n:
                raise lost()
        event.listen(engine, "commit", count)
        try:
            yield seen
        finally:
            event.remove(engine, "commit", count)
    else:
        real = engine.dialect.do_commit

        def after(dbapi_connection):
            real(dbapi_connection)  # the server really commits
            seen.append(1)
            if n is not None and len(seen) == n:
                raise lost()
        with mock.patch.object(engine.dialect, "do_commit", after):
            yield seen


@contextmanager
def outage(engine):
    """Every NEW connection fails. The pool is emptied first, because a warm pool would never reconnect and a listener
    alone would prove nothing. Yields the list of connection attempts that were refused (the proof that it fired)."""
    fired: list[int] = []

    def refuse(dialect, conn_rec, cargs, cparams):
        fired.append(1)
        raise OperationalError("connect", {}, Driver(None, "connection refused"))
    event.listen(engine, "do_connect", refuse)
    engine.dispose()
    try:
        yield fired
    finally:
        event.remove(engine, "do_connect", refuse)


# ======================= part 1: offline =======================

def sqlite_engine():
    e = create_engine("sqlite://")
    with e.begin() as c:
        c.execute(text("CREATE TABLE t (v INTEGER)"))
    return e


def put(e, v):
    with e.begin() as c:
        c.execute(text("INSERT INTO t VALUES (:v)"), {"v": v})


def rows(e):
    with e.connect() as c:
        return [r[0] for r in c.execute(text("SELECT v FROM t ORDER BY v"))]


def test_a_before_persistence_fault_fails_only_the_chosen_commit_and_saves_nothing_for_it():
    e = sqlite_engine()
    with nth_commit(e, 2, "before") as seen:
        put(e, 1)
        with pytest.raises(OperationalError):
            put(e, 2)
        put(e, 3)  # injected once only
    assert len(seen) == 3 and rows(e) == [1, 3]
    put(e, 4)
    assert len(seen) == 3  # the listener is gone


def test_a_lost_acknowledgement_fault_saves_the_data_and_still_raises():
    e = sqlite_engine()
    with nth_commit(e, 2, "ack_lost") as seen:
        put(e, 1)
        with pytest.raises(OperationalError):
            put(e, 2)
        put(e, 3)
    assert len(seen) == 3 and rows(e) == [1, 2, 3]
    assert "do_commit" not in vars(e.dialect)  # the patch is gone


def test_without_a_number_the_helper_only_counts_and_a_bad_model_is_refused():
    e = sqlite_engine()
    with nth_commit(e, None, "before") as before, nth_commit(e, None, "ack_lost") as after:
        put(e, 1)
        put(e, 2)
    assert len(before) == len(after) == 2 and rows(e) == [1, 2]
    with pytest.raises(ValueError), nth_commit(e, 1, "both"):
        pass


def test_the_helpers_remove_themselves_even_when_the_block_raises():
    e = sqlite_engine()
    for model in ("before", "ack_lost"):
        with pytest.raises(KeyError), nth_commit(e, 1, model):
            raise KeyError("x")
        put(e, 9)  # no leftover listener or patch can fail this commit
    assert rows(e) == [9, 9]


def test_the_outage_helper_refuses_new_connections_proves_it_fired_and_then_recovers():
    e = sqlite_engine()
    with outage(e) as fired:
        with pytest.raises(OperationalError):
            e.connect()
        assert fired == [1]
    with e.connect() as c:  # a fresh connection works again
        assert c.execute(text("SELECT 1")).scalar_one() == 1
    assert fired == [1]


def test_an_injected_connection_failure_is_classified_by_the_real_transaction_helper_before_any_commit():
    # the boundary the PostgreSQL outage tests rely on: the failure is raised while the transaction is being opened,
    # inside short_txn's own try block, so it is a DatabaseUnavailable and never an unknown commit
    from tradeplat.market_data._network_repository_txn import short_txn
    from tradeplat.market_data.network_authorization_contract import DatabaseUnavailable, UnknownCommitOutcome
    e = create_engine("sqlite://")
    with outage(e) as fired:
        with pytest.raises(DatabaseUnavailable) as caught:
            with short_txn(e):
                pytest.fail("the transaction body must never run")
        assert fired and not isinstance(caught.value, UnknownCommitOutcome)
    assert "connection refused" not in str(caught.value) + repr(caught.value)  # a fixed error, no driver text


def test_this_module_neither_sleeps_nor_names_a_real_host_or_a_real_transport():
    source = Path(__file__).read_text(encoding="utf-8")
    for needle in ("sle" + "ep(", "soc" + "ket", "req" + "uests", "url" + "lib", "HTTP" + "Transport(",
                   "binance" + ".com", "coin" + "gecko.com"):
        assert needle not in source, needle


def test_every_provider_state_write_of_this_module_is_scoped_to_its_provider_row():
    import ast
    tree = ast.parse(Path(__file__).read_text(encoding="utf-8"))
    bare = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and getattr(node.func, "id", None) == "sql":
            body = "".join(c.value for a in node.args[:2] for c in ast.walk(a)
                           if isinstance(c, ast.Constant) and isinstance(c.value, str))
            if ("UPDATE provider" + "_state") in body or ("DELETE FROM provider" + "_state") in body:  # noqa: S608
                if "WHERE provider" not in body:
                    bare.append(node.lineno)
    assert bare == []


# ======================= part 2: real PostgreSQL (CI only) =======================

@pytest.fixture
def observer(postgres_db):
    """A second engine that is never faulted: what the database REALLY holds is only ever read through it."""
    e = create_engine(postgres_db)
    try:
        yield e
    finally:
        e.dispose()


def world(obs):
    """Everything a session must NOT change: authorization, events, deployments, policies, audit, other capabilities."""
    counts = tuple(sql(obs, f"SELECT count(*) FROM {t}")[0][0]  # noqa: S608  (fixed table names)
                   for t in ("network_authorization", "network_authorization_event", "network_deployment",
                             "network_policy_snapshot", "audit_log"))
    return counts, others(obs)


def bad_request(_request):
    return httpx.Response(400, json={"code": -1, "msg": "bad"})


def limited(_request):
    return httpx.Response(429, headers={"Retry-After": "90"})


def broken(session):
    """The terminal state of a session whose gate ended with an unknown or failed save."""
    assert session._state.phase is SessionPhase.BROKEN and session._state.broken_reason is BreakReason.GATE_ENDED
    assert session.cleanup_complete and session.finish_status is S.SKIPPED_BROKEN  # SOURCE: gate finish() when _broken
    with pytest.raises(SessionClosed):
        get(session)


class RowHold:
    """Holds the provider row from a handler: it is taken between the check and the record, and it stays open until
    the test releases it in a finally, after the record attempt has failed."""

    def __init__(self, engine, name):
        self.engine, self.name, self.conn = engine, name, None

    def take(self):
        self.conn = self.engine.connect()
        self.conn.execute(text("SELECT provider FROM provider_state WHERE provider = :n FOR UPDATE"), {"n": self.name})

    def release(self):
        if self.conn is not None:
            try:
                self.conn.rollback()
            finally:
                self.conn.close()
                self.conn = None


# ---------- CHECK: the marker commit is uncertain ----------

@MODELS
def test_pg_an_uncertain_check_commit_sends_nothing_and_breaks_the_session_for_good(engine, observer, model):
    prepare(engine)
    before = world(observer)
    with opened(engine) as (session, wire):
        with nth_commit(engine, 1, model) as seen, pytest.raises(ProviderGateUnavailable) as caught:
            get(session)
        assert not isinstance(caught.value, CapabilityGateRefused) and caught.value.request_sent is False
        assert wire.calls == [] and len(seen) == 1  # nothing sent, and COMMIT was attempted once and never retried
        clean(caught.value)
        broken(session)
        holder, epoch, _until = marker(observer)  # read through the second engine
        if model == "before":
            assert (holder, epoch) == (None, 0)  # CI-PROVEN: gate test, before_commit
        else:
            assert holder is not None and epoch == 1  # CI-PROVEN: gate test, ack_lost: saved, session told nothing
    assert world(observer) == before


@MODELS
def test_pg_a_later_session_obeys_whatever_the_uncertain_check_really_saved(engine, observer, model):
    prepare(engine)
    with opened(engine) as (old, _w):
        with nth_commit(engine, 1, model), pytest.raises(ProviderGateUnavailable):
            get(old)
    with opened(engine) as (new, wire):
        if model == "ack_lost":
            with pytest.raises(ProviderGateUnavailable) as caught:
                get(new)  # the saved marker is live: refused, never sent
            assert not isinstance(caught.value, CapabilityGateRefused) and wire.calls == []
            expire(engine)
        assert get(new).status == 200 and marker(observer)[1] == (2 if model == "ack_lost" else 1)


# ---------- RECORD: the restriction commit is uncertain ----------

def test_pg_a_restriction_is_the_second_commit_of_its_request(engine, observer):
    prepare(engine)
    with opened(engine, limited) as (session, wire):
        with nth_commit(engine, None, "before") as seen, pytest.raises(RateLimited):
            get(session)
        assert len(seen) == 2 and wire.calls == [PATH]  # SOURCE: the check commits, then the record commits
        assert restriction(observer)[3] == 1


@MODELS
def test_pg_an_uncertain_restriction_commit_breaks_the_session_and_is_never_retried(engine, observer, model):
    prepare(engine)
    before = world(observer)
    with opened(engine, limited) as (session, wire):
        with nth_commit(engine, 2, model) as seen, pytest.raises(ProviderGateUnavailable) as caught:
            get(session)
        # the 429 WAS observed, so the send is certain; the caller gets the gate failure, not the 429
        assert not isinstance(caught.value, RateLimited) and caught.value.request_sent is True  # SOURCE: http.py
        assert wire.calls == [PATH] and len(seen) == 2  # one injected failure, no further commit attempt
        clean(caught.value)
        broken(session)
        holder, epoch, _until = marker(observer)
        assert holder is not None and epoch == 1  # the record never changes marker ownership (CI-PROVEN)
        manual, ban, cooldown, strikes, *_ = restriction(observer)
        assert strikes == (0 if model == "before" else 1)  # CI-PROVEN: gate test, uncertain record commit
        assert (cooldown is None) == (model == "before") and manual is False and ban is None
    assert world(observer) == before


@MODELS
def test_pg_a_later_session_obeys_the_restriction_that_may_have_been_saved(engine, observer, model):
    prepare(engine)
    with opened(engine, limited) as (old, _w):
        with nth_commit(engine, 2, model), pytest.raises(ProviderGateUnavailable):
            get(old)
    with opened(engine) as (new, wire):
        # SOURCE: authorize_request checks restrictions before the marker, so a saved cooldown is reported as one
        # (RateLimited is a ProviderError, not a ProviderGateUnavailable); with nothing saved, the marker refuses
        with pytest.raises(RateLimited if model == "ack_lost" else ProviderGateUnavailable) as caught:
            get(new)
        assert isinstance(caught.value, RateLimited) == (model == "ack_lost") and wire.calls == []
        assert caught.value.request_sent is False


# ---------- FINISH: the release commit is uncertain ----------

@MODELS
def test_pg_an_uncertain_finish_commit_is_failed_and_never_retried(engine, observer, model):
    prepare(engine)
    with opened(engine, bad_request) as (session, wire):
        with pytest.raises(ProviderError):
            get(session)
        held = marker(observer)
        assert held[0] is not None
        before = world(observer)
        with nth_commit(engine, 1, model) as seen:
            session.close()  # never raises for a database failure
            session.close()
            assert len(seen) == 1  # the release was attempted once; a repeated close does not retry
        assert session.cleanup_complete and session.finish_status is S.FAILED  # CI-PROVEN: gate finish tests
        assert marker(observer)[0] == (held[0] if model == "before" else None)  # what the database really holds
        assert session._state.phase is SessionPhase.CLOSED
        with pytest.raises(SessionClosed):
            get(session)
        assert world(observer) == before and wire.calls == [PATH]
    with opened(engine) as (later, w2):
        if model == "before":
            with pytest.raises(ProviderGateUnavailable):
                get(later)  # the retained marker is live
            assert w2.calls == []
        else:
            assert get(later).status == 200 and marker(observer)[1] == 2  # released: free, epoch counter kept


# ---------- timeouts ----------

@LIMITS
def test_pg_a_check_that_times_out_is_a_temporary_refusal_and_the_session_recovers(engine, observer, monkeypatch,
                                                                                 bounds):
    prepare(engine)
    before = world(observer)
    with opened(engine) as (session, wire):
        with limits(monkeypatch, **bounds), hold(engine, SPOT), pytest.raises(ProviderGateUnavailable) as caught:
            get(session)
        assert not isinstance(caught.value, CapabilityGateRefused) and caught.value.request_sent is False
        clean(caught.value)
        assert wire.calls == [] and marker(observer) == (None, 0, None)  # CI-PROVEN: nothing was saved
        assert session._gate.ended is False and session._state.phase is SessionPhase.ACTIVE
        assert get(session).status == 200 and marker(observer)[1] == 1  # the same session works once the row is free
    assert world(observer) == before


@LIMITS
def test_pg_a_restriction_record_that_times_out_breaks_the_session_and_saves_nothing(engine, observer, monkeypatch,
                                                                                    bounds):
    prepare(engine)
    before = world(observer)
    row = RowHold(engine, SPOT)

    def holding(request):
        row.take()  # between the successful check and the record: the row stays held until the finally below
        return limited(request)

    try:
        with opened(engine, holding) as (session, wire):
            with limits(monkeypatch, **bounds), pytest.raises(ProviderGateUnavailable) as caught:
                get(session)
            assert caught.value.request_sent is True and wire.calls == [PATH]  # CI-PROVEN: record timeout
            clean(caught.value)
            broken(session)
    finally:
        row.release()
    holder, epoch, _until = marker(observer)
    assert holder is not None and epoch == 1 and restriction(observer)[3] == 0  # the marker stays, no restriction
    assert world(observer) == before


@LIMITS
def test_pg_a_finish_that_times_out_is_failed_without_raising_and_the_marker_stays(engine, observer, monkeypatch,
                                                                                  bounds):
    prepare(engine)
    with opened(engine, bad_request) as (session, _wire):
        with pytest.raises(ProviderError):
            get(session)
        held = marker(observer)
        with limits(monkeypatch, **bounds), hold(engine, SPOT):
            session.close()
        assert session.cleanup_complete and session.finish_status is S.FAILED  # CI-PROVEN: gate finish timeout
        assert marker(observer) == held and session._state.phase is SessionPhase.CLOSED


# ---------- outages ----------

def test_pg_an_outage_on_check_is_a_temporary_refusal_and_the_session_recovers(engine, observer):
    prepare(engine)
    before = world(observer)
    with opened(engine) as (session, wire):
        with outage(engine) as fired, pytest.raises(ProviderGateUnavailable) as caught:
            get(session)
        assert fired  # the injected connection failure really happened on the intended operation
        assert not isinstance(caught.value, CapabilityGateRefused) and caught.value.request_sent is False
        clean(caught.value)
        assert wire.calls == [] and session._gate.ended is False and session._state.phase is SessionPhase.ACTIVE
        assert sql(engine, "SELECT 1")[0][0] == 1  # a fresh connection works after the listener is removed
        assert get(session).status == 200 and marker(observer)[1] == 1
    assert world(observer) == before


def test_pg_an_outage_on_the_restriction_record_breaks_the_session_and_saves_nothing(engine, observer):
    prepare(engine)
    before = world(observer)
    stack = ExitStack()
    fired_lists = []

    def dropping(request):
        fired_lists.append(stack.enter_context(outage(engine)))  # after the check committed, before the record
        return limited(request)

    try:
        with opened(engine, dropping) as (session, wire):
            with pytest.raises(ProviderGateUnavailable) as caught:
                get(session)
            assert fired_lists and fired_lists[0]  # the outage fired during the record
            assert caught.value.request_sent is True and wire.calls == [PATH]
            clean(caught.value)
            stack.close()  # the database is back
            broken(session)
    finally:
        stack.close()
    assert sql(engine, "SELECT 1")[0][0] == 1
    holder, epoch, _until = marker(observer)
    assert holder is not None and epoch == 1 and restriction(observer)[3] == 0
    assert world(observer) == before


def test_pg_an_outage_on_finish_is_failed_without_raising_and_the_marker_stays(engine, observer):
    prepare(engine)
    with opened(engine, bad_request) as (session, _wire):
        with pytest.raises(ProviderError):
            get(session)
        held = marker(observer)
        with outage(engine) as fired:
            session.close()
        assert fired and session.cleanup_complete and session.finish_status is S.FAILED
        assert marker(observer) == held and sql(engine, "SELECT 1")[0][0] == 1


# ---------- the fault never leaks into the other capabilities ----------

def test_pg_a_fault_on_one_session_leaves_every_other_row_and_table_untouched(engine, observer):
    prepare(engine)
    with opened(engine, limited) as (session, _wire):
        before = world(observer)
        with nth_commit(engine, 2, "ack_lost"), pytest.raises(ProviderGateUnavailable):
            get(session)
        assert world(observer) == before  # others() excludes the faulted capability's own row
