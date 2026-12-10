"""Worker lease and fenced writes (D-017).

The tests at the top need no PostgreSQL. Everything that claims something about locks, expiry or concurrency uses
`postgres_db` and REAL connections: skipped locally without TEST_POSTGRES_URL, required in CI. SQLite proves none of it.
"""
import ast
import inspect
import threading
import time
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, event, func, select, text
from sqlalchemy.exc import DataError, DBAPIError, InvalidRequestError, OperationalError
from sqlalchemy.orm import Session

from tests.test_market_data_validation import NOW, T0, H, candle
from tradeplat.core.config import ROOT
from tradeplat.core.timeframes import Timeframe
from tradeplat.db import AuditLog, CandleRow, MarketDataIssue, WorkerLeaseRow, make_sessionmaker
from tradeplat.market_data import lease as lease_mod
from tradeplat.market_data.lease import (
    MARKET_SYNC,
    AcquireRefusal,
    CommitOutcomeUnknown,
    FenceViolation,
    Lease,
    LeaseBackendError,
    LeaseLost,
    LeaseRowMissing,
    acquire,
    record_sync_failure_fenced,
    release,
    renew,
    store_batch_fenced,
)
from tradeplat.market_data.models import Exchange
from tradeplat.market_data.repository import StoreResult, store_candles
from tradeplat.market_data.validation import normalize_batch

# one candle to store and one invalid candle to record as an issue: a write that touches two tables
BATCH = normalize_batch([candle(), candle(open_time_ms=T0 - H, provider_close_time_ms=T0 - 1, high=D("1"))], NOW)
SERIES = (Exchange.BINANCE, "BTCUSDT", Timeframe.H1)
SOMEONE = Lease(MARKET_SYNC, "holder-a", 1, datetime(2026, 12, 8, tzinfo=UTC))


# --- no database needed ---

def test_the_batch_used_here_writes_to_two_tables():
    assert (len(BATCH.accepted), len(BATCH.rejected)) == (1, 1)


@pytest.mark.parametrize("call", [
    lambda e: acquire(e, MARKET_SYNC, "holder-a"),
    lambda e: renew(e, SOMEONE),
    lambda e: release(e, SOMEONE),
    lambda e: store_batch_fenced(e, SOMEONE, BATCH, series=SERIES),
    lambda e: record_sync_failure_fenced(e, SOMEONE, SERIES, RuntimeError()),
], ids=["acquire", "renew", "release", "store_batch_fenced", "record_sync_failure_fenced"])
def test_every_operation_refuses_sqlite_without_touching_it(call):
    engine, connected = create_engine("sqlite://"), []
    event.listen(engine, "connect", lambda *args: connected.append(True))
    with pytest.raises(LeaseBackendError, match="PostgreSQL"):
        call(engine)
    assert connected == []


@pytest.mark.parametrize(("name", "holder", "label"), [
    ("", "h", None), ("n" * 33, "h", None), (MARKET_SYNC, "", None), (MARKET_SYNC, "   ", None),
    (MARKET_SYNC, "h" * 37, None), (MARKET_SYNC, "h", "x" * 65),
])
def test_invalid_names_are_refused(name, holder, label):
    with pytest.raises(ValueError):
        acquire(create_engine("sqlite://"), name, holder, label=label)


def test_a_write_takes_only_a_batch_result():
    with pytest.raises(TypeError):
        store_batch_fenced(create_engine("sqlite://"), SOMEONE, [candle()], series=SERIES)


def test_ownership_check_rejects_wrong_holder_wrong_token_and_expiry():
    now = datetime(2026, 12, 8, tzinfo=UTC)
    later = now + timedelta(seconds=1)

    def row(holder="holder-a", token=1, expires=later):
        return SimpleNamespace(holder_id=holder, fencing_token=token, expires_at=expires)

    lease_mod._check(row(), SOMEONE, now)
    for bad in (row(holder="holder-b"), row(holder=None), row(token=2), row(expires=None), row(expires=now)):
        with pytest.raises(LeaseLost):
            lease_mod._check(bad, SOMEONE, now)


def test_approved_timings():
    assert (lease_mod.TTL, lease_mod.RENEW_EVERY) == (timedelta(seconds=60), timedelta(seconds=15))
    assert (lease_mod.LOCK_TIMEOUT_MS, lease_mod.STATEMENT_TIMEOUT_MS,
            lease_mod.IDLE_IN_TRANSACTION_TIMEOUT_MS) == (5_000, 10_000, 15_000)


def test_no_public_function_hands_out_a_session_or_connection():
    public = {n: f for n, f in inspect.getmembers(lease_mod, inspect.isfunction)
              if not n.startswith("_") and f.__module__ == lease_mod.__name__}
    assert set(public) == {"acquire", "renew", "release", "store_batch_fenced", "record_sync_failure_fenced",
                           "store_symbols_fenced", "store_tickers_fenced"}
    for f in public.values():
        signature = inspect.signature(f)
        annotations = [str(p.annotation) for p in signature.parameters.values()] + [str(signature.return_annotation)]
        assert not [a for a in annotations if "Session" in a or "Connection" in a], f.__name__


def test_no_other_application_module_uses_the_private_guard():
    sources = [p for p in (ROOT / "tradeplat").rglob("*.py") if p.name != "lease.py"]
    assert sources
    for path in sources:
        text_ = path.read_text(encoding="utf-8")
        assert "_guard(" not in text_ and "_transaction(" not in text_, path


SESSION_METHODS = {"scalar", "scalars", "add", "add_all", "flush"}  # what repository.py may call on its session
SESSION_RECEIVERS = {"record_issue", "store_candles", "stored_open_times"}  # its own functions it may pass it to
SQLALCHEMY_IMPORTS = {("sqlalchemy", "select"), ("sqlalchemy.orm", "Session")}


def transaction_violations(source: str) -> list[str]:
    """What in `source` could control, or send raw SQL on, a Session it was given.

    A static check against ACCIDENTS. It cannot stop deliberately dynamic or malicious code.
    """
    tree = ast.parse(source)
    parents = {child: parent for parent in ast.walk(tree) for child in ast.iter_child_nodes(parent)}
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found += [f"import {a.name}" for a in node.names if a.name.startswith("sqlalchemy")]
        elif isinstance(node, ast.ImportFrom) and (node.module or "").startswith("sqlalchemy"):
            found += [f"import {a.name}" for a in node.names
                      if a.asname or (node.module, a.name) not in SQLALCHEMY_IMPORTS]
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "Session":
            found.append("creates a Session")
        elif isinstance(node, ast.FunctionDef):
            arguments = node.args.posonlyargs + node.args.args + node.args.kwonlyargs
            sessions = {a.arg for a in arguments if isinstance(a.annotation, ast.Name) and a.annotation.id == "Session"}
            for use in (n for statement in node.body for n in ast.walk(statement)):
                if not (isinstance(use, ast.Name) and use.id in sessions):
                    continue
                parent = parents[use]
                if isinstance(parent, ast.Attribute):
                    if parent.attr not in SESSION_METHODS:
                        found.append(f"session.{parent.attr}")
                elif not (isinstance(parent, ast.Call) and use in parent.args
                          and isinstance(parent.func, ast.Name) and parent.func.id in SESSION_RECEIVERS):
                    found.append(f"session handed elsewhere in {node.name}")
    return found


def test_the_repository_never_controls_the_transaction_it_is_given():
    """The fence relies on this: `store_batch` runs inside the lease transaction."""
    source = (ROOT / "tradeplat" / "market_data" / "repository.py").read_text(encoding="utf-8")
    assert transaction_violations(source) == []


@pytest.mark.parametrize("body", [
    "s.commit()", "s.rollback()", "s.close()", "s.begin()", "s.begin_nested()", "s.execute(q)",
    "s.connection().commit()", "s.connection().rollback()", "s.get_transaction().commit()",
    "s.get_bind().connect()", "getattr(s, 'commit')()", "alias = s", "helper(s)",
])
def test_the_static_check_catches_transaction_control(body):
    assert transaction_violations(f"def write(s: Session):\n    {body}\n")


@pytest.mark.parametrize("line", [
    "from sqlalchemy import text", "from sqlalchemy import select as text", "from sqlalchemy import event",
    "import sqlalchemy", "other = Session(engine)",
])
def test_the_static_check_catches_new_ways_into_sqlalchemy(line):
    assert transaction_violations(line)


# --- commit refusal: real SQLite sessions, no PostgreSQL ---

def audit_actions(engine) -> list[str]:
    with Session(engine) as s:
        return list(s.scalars(select(AuditLog.action).order_by(AuditLog.id)))


@pytest.fixture
def sqlite_engine(db_url):
    e = make_sessionmaker(db_url).kw["bind"]
    yield e
    e.dispose()


@pytest.mark.parametrize("how", ["session", "its transaction"])
def test_commit_is_refused_before_anything_is_committed(sqlite_engine, how):
    with pytest.raises(FenceViolation), Session(sqlite_engine) as s, s.begin(), lease_mod._refuse_commit(s):
        s.add(AuditLog(actor="t", action="early", detail={}))
        s.flush()  # a flush is not a commit and must stay allowed
        (s if how == "session" else s.get_transaction()).commit()
    assert audit_actions(sqlite_engine) == []


def test_a_swallowed_refusal_still_fails_and_rolls_back(sqlite_engine):
    with pytest.raises(FenceViolation, match="suppressed"), Session(sqlite_engine) as s, s.begin():
        with lease_mod._refuse_commit(s):
            s.add(AuditLog(actor="t", action="early", detail={}))
            try:
                s.commit()
            except FenceViolation:
                pass
            assert audit_actions(sqlite_engine) == []
    assert audit_actions(sqlite_engine) == []


@pytest.mark.parametrize("fails", [False, True])
def test_the_listener_is_removed_afterwards(sqlite_engine, fails):
    with Session(sqlite_engine) as s:
        try:
            with lease_mod._refuse_commit(s):
                if fails:
                    raise KeyError("something else")
        except KeyError:
            pass
        s.add(AuditLog(actor="t", action="later", detail={}))
        s.commit()
    assert audit_actions(sqlite_engine) == ["later"]


def test_other_sessions_can_still_commit(sqlite_engine):
    with Session(sqlite_engine) as guarded, lease_mod._refuse_commit(guarded), Session(sqlite_engine) as other:
        other.add(AuditLog(actor="t", action="unrelated", detail={}))
        other.commit()
    assert audit_actions(sqlite_engine) == ["unrelated"]


@pytest.mark.parametrize("end", ["commit", "rollback", "close"])
def test_sqlalchemy_refuses_further_work_after_the_transaction_ends_inside_begin(end):
    """The library behaviour behind the backstop: inside `with s.begin()`, no second transaction can start."""
    engine = create_engine("sqlite://")
    with Session(engine) as s, s.begin():
        s.execute(text("SELECT 1"))
        getattr(s, end)()
        with pytest.raises(InvalidRequestError):
            s.execute(text("SELECT 1"))


# --- the guard's wiring, on SQLite with the PostgreSQL parts replaced. Proves NOTHING about locks or expiry. ---

@pytest.fixture
def stand_in(sqlite_engine, monkeypatch):
    """The real `_guard`, `_transaction_id` and `store_batch_fenced`; only the transaction opener, the clock and the
    two PostgreSQL SQL FUNCTIONS are fake. The fake id counts how many transactions this connection has ended through
    SQLAlchemy, so it cannot see raw SQL and never answers NULL. Real behaviour needs the PostgreSQL tests."""
    def add_functions(dbapi_connection, record):
        ended = record.info["ended"] = [0]
        for name in ("pg_current_xact_id", "pg_current_xact_id_if_assigned"):
            dbapi_connection.create_function(name, 0, lambda: str(ended[0]))

    def count(connection):
        connection.info["ended"][0] += 1

    event.listen(sqlite_engine, "connect", add_functions)
    event.listen(sqlite_engine, "commit", count)
    event.listen(sqlite_engine, "rollback", count)
    sqlite_engine.dispose()  # so every connection from here on has the functions

    @contextmanager
    def transaction(engine):
        with Session(engine) as s, s.begin():
            yield s
            s.flush()

    monkeypatch.setattr(lease_mod, "_transaction", transaction)
    monkeypatch.setattr(lease_mod, "_db_now", lambda s: datetime.now(UTC).replace(tzinfo=None))
    return sqlite_engine


def test_wiring_normal_write_commits_once(stand_in):
    result = store_batch_fenced(stand_in, take(stand_in), BATCH, series=SERIES)
    assert result == StoreResult(inserted=1, rejected_recorded=1)
    assert counts(stand_in) == (1, 1)


@pytest.mark.parametrize("swallow", [False, True])
def test_wiring_commit_inside_a_protected_write_stores_nothing(stand_in, monkeypatch, swallow):
    lease = take(stand_in)

    def try_to_commit(s):
        try:
            s.commit()
        except FenceViolation:
            assert counts(stand_in) == (0, 0)  # refused BEFORE the commit
            if not swallow:
                raise

    during_write(monkeypatch, try_to_commit)
    with pytest.raises(FenceViolation):
        store_batch_fenced(stand_in, lease, BATCH, series=SERIES)
    assert counts(stand_in) == (0, 0)


@pytest.mark.parametrize(("end", "left"), [("commit", (1, 1)), ("rollback", (0, 0))])
def test_wiring_a_connection_level_boundary_is_detected(stand_in, monkeypatch, end, left):
    """Unsupported misuse. After `commit`, BATCH STAYS (not atomic); only LATER is rolled back."""
    lease = take(stand_in)

    def escape_then_write(s):
        getattr(s.connection(), end)()
        store_candles(s, [LATER])

    during_write(monkeypatch, escape_then_write)
    with pytest.raises(FenceViolation, match="has ended"):
        store_batch_fenced(stand_in, lease, BATCH, series=SERIES)
    assert counts(stand_in) == left


def statements(engine) -> list[str]:
    """Every SQL statement sent on `engine` from now on."""
    sent: list[str] = []
    event.listen(engine, "before_cursor_execute", lambda _c, _cur, statement, *_: sent.append(statement))
    return sent


@pytest.mark.parametrize("assign", [True, False])
def test_the_transaction_id_query_does_not_flush(stand_in, assign):
    with Session(stand_in) as s, s.begin():
        s.add(AuditLog(actor="t", action="pending", detail={}))
        sent = statements(stand_in)
        assert lease_mod._transaction_id(s, assign=assign) is not None
        assert len(s.new) == 1 and len(sent) == 1  # only the id query itself


@pytest.mark.parametrize("actor", ["t", None], ids=["valid row", "row that cannot be inserted"])
def test_wiring_pending_changes_are_not_sent_after_a_boundary(stand_in, monkeypatch, actor):
    """The check comes before the flush, so a bad pending row cannot replace FenceViolation with its own error."""
    lease = take(stand_in)

    def escape_leaving_a_change(s):
        s.connection().commit()
        s.add(AuditLog(actor=actor, action="after the boundary", detail={}))

    during_write(monkeypatch, escape_leaving_a_change)
    sent = statements(stand_in)
    with pytest.raises(FenceViolation, match="has ended"):
        store_batch_fenced(stand_in, lease, BATCH, series=SERIES)
    assert not [q for q in sent if AuditLog.__tablename__ in q]
    assert audit_actions(stand_in) == []


def test_wiring_a_repeated_issue_is_updated_between_the_two_checks(stand_in):
    """`record_issue` leaves a repeat unflushed, so the guard's own flush sends it."""
    lease = take(stand_in)
    store_batch_fenced(stand_in, lease, BATCH, series=SERIES)
    sent = statements(stand_in)
    store_batch_fenced(stand_in, lease, BATCH, series=SERIES)
    update = f"UPDATE {MarketDataIssue.__tablename__}"
    assert ["update" if q.startswith(update) else "check"
            for q in sent if q.startswith(update) or "if_assigned" in q] == ["check", "update", "check"]
    with Session(stand_in) as s:
        assert s.scalars(select(MarketDataIssue.occurrences)).all() == [2]


def test_wiring_the_final_check_does_not_trust_the_cached_row(stand_in, monkeypatch):
    lease = take(stand_in)
    during_write(monkeypatch, lambda s: s.execute(text("UPDATE worker_lease SET fencing_token = 99")))
    with pytest.raises(LeaseLost):
        store_batch_fenced(stand_in, lease, BATCH, series=SERIES)
    assert counts(stand_in) == (0, 0)


def test_wiring_renew_survives_the_fresh_reread(stand_in):
    lease = take(stand_in)
    renewed = renew(stand_in, lease)
    assert renewed.expires_at > lease.expires_at
    assert row(stand_in).expires_at == renewed.expires_at.replace(tzinfo=None)  # SQLite drops the zone


# --- PostgreSQL only ---

@pytest.fixture
def engine(postgres_db):
    e = create_engine(postgres_db)
    yield e
    e.dispose()  # before postgres_db downgrades the schema


@pytest.fixture
def quick(monkeypatch):
    """Short lock wait, so "is it blocked?" answers fast."""
    monkeypatch.setattr(lease_mod, "LOCK_TIMEOUT_MS", 300)


def take(engine, holder="holder-a") -> Lease:
    result = acquire(engine, MARKET_SYNC, holder)
    assert isinstance(result, Lease), result
    return result


def row(engine) -> WorkerLeaseRow:
    with Session(engine) as s:
        return s.get(WorkerLeaseRow, MARKET_SYNC)


def counts(engine) -> tuple[int, int]:
    """(candles, issues) as another connection sees them: committed data only."""
    with Session(engine) as s:
        return (s.scalar(select(func.count()).select_from(CandleRow)),
                s.scalar(select(func.count()).select_from(MarketDataIssue)))


def expire(engine) -> None:
    with engine.begin() as c:
        c.execute(text("UPDATE worker_lease SET expires_at = clock_timestamp() - interval '1 second'"))


def during_write(monkeypatch, action, *, before=None):
    """Run `action(session)` inside the fenced transaction, after the real write and before the commit."""
    real = lease_mod.store_batch

    def wrapper(s, batch, *, now=None):
        if before:
            before(s)
        result = real(s, batch, now=now)
        action(s)
        return result

    monkeypatch.setattr(lease_mod, "store_batch", wrapper)


def test_first_acquisition(engine):
    lease = take(engine)
    stored = row(engine)
    assert (lease.fencing_token, stored.fencing_token, stored.holder_id) == (1, 1, "holder-a")
    assert stored.expires_at - stored.acquired_at == lease_mod.TTL
    assert stored.heartbeat_at == stored.acquired_at


def test_a_competitor_cannot_take_an_unexpired_lease(engine):
    take(engine)
    assert acquire(engine, MARKET_SYNC, "holder-b") is AcquireRefusal.HELD_BY_OTHER
    assert acquire(engine, MARKET_SYNC, "holder-a") is AcquireRefusal.HELD_BY_OTHER
    assert (row(engine).holder_id, row(engine).fencing_token) == ("holder-a", 1)


def test_simultaneous_acquisition_has_exactly_one_winner(engine):
    for round_ in range(10):
        barrier, results = threading.Barrier(2), []

        def contend(holder, barrier=barrier, results=results):
            barrier.wait(timeout=10)
            results.append(acquire(engine, MARKET_SYNC, holder))

        threads = [threading.Thread(target=contend, args=(f"{round_}-{i}",)) for i in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
        winners = [r for r in results if isinstance(r, Lease)]
        assert len(results) == 2 and len(winners) == 1, results
        assert winners[0].fencing_token == round_ + 1
        assert release(engine, winners[0])


def test_expired_lease_is_taken_over_with_a_higher_token(engine):
    old = take(engine)
    expire(engine)
    new = take(engine, "holder-b")
    assert (old.fencing_token, new.fencing_token) == (1, 2)


def test_renewal_extends_the_lease_and_keeps_the_token(engine):
    lease = take(engine)
    renewed = renew(engine, lease)
    assert renewed.expires_at > lease.expires_at and renewed.fencing_token == lease.fencing_token
    assert row(engine).heartbeat_at > row(engine).acquired_at


def test_stale_holders_cannot_renew(engine):
    old = take(engine)
    expire(engine)
    with pytest.raises(LeaseLost, match="expired"):  # nobody took over, and it still cannot be revived
        renew(engine, old)
    new = take(engine, "holder-b")
    before = row(engine).expires_at
    for stale in (old, replace(new, fencing_token=1), replace(new, holder_id="holder-a")):
        with pytest.raises(LeaseLost):
            renew(engine, stale)
    assert row(engine).expires_at == before


def test_release_frees_the_lease_and_keeps_the_token(engine):
    lease = take(engine)
    assert release(engine, lease) is True
    free = row(engine)
    assert (free.holder_id, free.expires_at, free.fencing_token) == (None, None, 1)
    assert release(engine, lease) is False
    assert take(engine, "holder-b").fencing_token == 2


def test_a_stale_holder_cannot_release_the_successor(engine):
    old = take(engine)
    expire(engine)
    take(engine, "holder-b")
    assert release(engine, old) is False
    assert row(engine).holder_id == "holder-b"


def test_the_holder_can_write(engine):
    result = store_batch_fenced(engine, take(engine), BATCH, series=SERIES)
    assert result == StoreResult(inserted=1, rejected_recorded=1)
    assert counts(engine) == (1, 1)


def test_a_stale_worker_cannot_write_after_a_takeover(engine):
    old = take(engine)
    expire(engine)
    new = take(engine, "holder-b")
    for stale in (old, replace(new, fencing_token=old.fencing_token), replace(new, holder_id=old.holder_id)):
        with pytest.raises(LeaseLost):
            store_batch_fenced(engine, stale, BATCH, series=SERIES)
    assert counts(engine) == (0, 0)


def test_takeover_is_blocked_during_a_write(engine, quick, monkeypatch):
    lease = take(engine)
    seen = []

    def observe(_session):
        seen.append((acquire(engine, MARKET_SYNC, "holder-b"), counts(engine)))

    during_write(monkeypatch, observe, before=observe)
    store_batch_fenced(engine, lease, BATCH, series=SERIES)
    assert seen == [(AcquireRefusal.LOCK_TIMEOUT, (0, 0))] * 2
    assert counts(engine) == (1, 1)


def test_a_failure_inside_the_write_rolls_everything_back(engine, monkeypatch):
    lease = take(engine)

    def fail(_session):
        raise RuntimeError("boom")

    during_write(monkeypatch, fail)
    with pytest.raises(RuntimeError, match="boom"):
        store_batch_fenced(engine, lease, BATCH, series=SERIES)
    assert counts(engine) == (0, 0)
    assert row(engine).holder_id == "holder-a"


def test_a_duplicate_key_from_another_writer_is_retried_in_a_new_transaction(engine, monkeypatch):
    lease = take(engine)

    def let_another_writer_in(s):
        real_add_all = s.add_all

        def add_all(rows):
            with Session(engine) as other, other.begin():
                store_candles(other, [candle(source="other")])
            real_add_all(rows)

        s.add_all = add_all

    during_write(monkeypatch, lambda _s: None, before=let_another_writer_in)
    result = store_batch_fenced(engine, lease, BATCH, series=SERIES)
    assert result == StoreResult(already_stored=1, rejected_recorded=1)
    assert counts(engine) == (1, 1)
    with Session(engine) as s:
        assert s.scalars(select(CandleRow.source)).all() == ["other"]  # the winner's row was not touched
        assert s.scalars(select(MarketDataIssue.occurrences)).all() == [1]  # the failed attempt counted nothing


def test_expiry_during_a_write_rolls_it_back_and_still_blocks_takeover(engine, quick, monkeypatch):
    monkeypatch.setattr(lease_mod, "TTL", timedelta(seconds=1))
    lease = take(engine)
    seen = []

    def outlive_the_lease(s):
        s.execute(select(func.pg_sleep(1.5)))
        seen.append(acquire(engine, MARKET_SYNC, "holder-b"))

    during_write(monkeypatch, outlive_the_lease)
    with pytest.raises(LeaseLost, match="expired"):
        store_batch_fenced(engine, lease, BATCH, series=SERIES)
    assert seen == [AcquireRefusal.LOCK_TIMEOUT]  # expired, but the successor must wait for the row lock
    assert counts(engine) == (0, 0)
    assert take(engine, "holder-b").fencing_token == 2


def test_a_locked_lease_row_times_out_and_writes_nothing(engine, quick):
    lease = take(engine)
    with engine.connect() as blocker, blocker.begin():
        blocker.execute(text("SELECT 1 FROM worker_lease FOR UPDATE"))
        with pytest.raises(OperationalError, match="lock timeout"):
            store_batch_fenced(engine, lease, BATCH, series=SERIES)
        with pytest.raises(OperationalError, match="lock timeout"):  # not "lost": ownership is simply unknown
            renew(engine, lease)
        assert acquire(engine, MARKET_SYNC, "holder-b") is AcquireRefusal.LOCK_TIMEOUT
    assert counts(engine) == (0, 0)


def test_a_statement_timeout_rolls_the_write_back(engine, monkeypatch):
    lease = take(engine)
    monkeypatch.setattr(lease_mod, "STATEMENT_TIMEOUT_MS", 300)
    during_write(monkeypatch, lambda s: s.execute(select(func.pg_sleep(2))))
    with pytest.raises(OperationalError, match="statement timeout"):
        store_batch_fenced(engine, lease, BATCH, series=SERIES)
    assert counts(engine) == (0, 0)


def test_a_paused_worker_loses_its_transaction(engine, monkeypatch):
    lease = take(engine)
    monkeypatch.setattr(lease_mod, "IDLE_IN_TRANSACTION_TIMEOUT_MS", 300)
    during_write(monkeypatch, lambda _s: time.sleep(1.5))
    with pytest.raises(DBAPIError):
        store_batch_fenced(engine, lease, BATCH, series=SERIES)
    assert counts(engine) == (0, 0)
    expire(engine)  # would hang or time out if the dead transaction still held the row
    assert take(engine, "holder-b").fencing_token == 2


def terminate(engine, pid) -> None:
    with engine.connect() as c:
        assert c.execute(select(func.pg_terminate_backend(pid, 5000))).scalar_one()


def test_a_connection_lost_during_the_write_stores_nothing(engine, monkeypatch):
    lease = take(engine)
    during_write(monkeypatch, lambda s: terminate(engine, s.scalar(select(func.pg_backend_pid()))))
    with pytest.raises(DBAPIError):
        store_batch_fenced(engine, lease, BATCH, series=SERIES)
    assert counts(engine) == (0, 0)
    assert renew(engine, lease).fencing_token == 1


def test_a_connection_lost_at_commit_is_reported_as_unknown(engine, monkeypatch):
    lease = take(engine)
    pids, checks = [], []
    during_write(monkeypatch, lambda s: pids.append(s.scalar(select(func.pg_backend_pid()))))
    real_check = lease_mod._check

    def check_then_cut_before_commit(*args):
        real_check(*args)
        checks.append(True)
        if len(checks) == 2:  # the final check: the next thing sent is COMMIT
            terminate(engine, pids[0])

    monkeypatch.setattr(lease_mod, "_check", check_then_cut_before_commit)
    with pytest.raises(CommitOutcomeUnknown):
        store_batch_fenced(engine, lease, BATCH, series=SERIES)
    assert counts(engine) == (0, 0)  # here it did not commit; in general the caller cannot know


LATER = candle(open_time_ms=T0 - 2 * H, provider_close_time_ms=T0 - H - 1)  # a further write, after BATCH


@pytest.mark.parametrize(("end", "error"), [
    ("commit", FenceViolation), ("rollback", InvalidRequestError), ("close", InvalidRequestError)])
def test_code_that_tries_to_end_the_transaction_stores_nothing(engine, monkeypatch, end, error):
    lease = take(engine)

    def end_it_then_write(s):
        getattr(s, end)()
        store_candles(s, [LATER])

    during_write(monkeypatch, end_it_then_write)
    with pytest.raises(error):
        store_batch_fenced(engine, lease, BATCH, series=SERIES)
    assert counts(engine) == (0, 0)


def test_a_swallowed_commit_stores_nothing(engine, monkeypatch):
    lease = take(engine)

    def try_to_commit(s):
        try:
            s.commit()
        except FenceViolation:
            pass

    during_write(monkeypatch, try_to_commit)
    with pytest.raises(FenceViolation, match="suppressed"):
        store_batch_fenced(engine, lease, BATCH, series=SERIES)
    assert counts(engine) == (0, 0)


@pytest.mark.parametrize("escape", [
    lambda s: s.execute(text("COMMIT")), lambda s: s.connection().commit()], ids=["raw sql", "connection"])
def test_unsupported_commit_escape_is_detected_but_cannot_be_undone(engine, monkeypatch, escape):
    """UNSUPPORTED misuse. BATCH is already committed and STAYS (not atomic); only what came after is rolled back."""
    lease = take(engine)

    def escape_then_lose_the_lease_and_write(s):
        escape(s)
        expire(engine)
        take(engine, "holder-b")  # possible: the escape released the row lock
        store_candles(s, [LATER])

    during_write(monkeypatch, escape_then_lose_the_lease_and_write)
    with pytest.raises(FenceViolation, match="has ended"):
        store_batch_fenced(engine, lease, BATCH, series=SERIES)
    assert counts(engine) == (1, 1)  # the damage already done; LATER was not stored
    assert row(engine).holder_id == "holder-b"


def test_the_transaction_id_is_stable_during_a_normal_write(engine, monkeypatch):
    lease = take(engine)
    real, seen = lease_mod._transaction_id, []

    def record(s, *, assign):
        seen.append(real(s, assign=assign))
        return seen[-1]

    monkeypatch.setattr(lease_mod, "_transaction_id", record)
    store_batch_fenced(engine, lease, BATCH, series=SERIES)
    assert len(seen) == 3 and seen[0] is not None and len(set(seen)) == 1
    assert counts(engine) == (1, 1)


def test_postgres_gives_a_different_id_after_a_commit(engine):
    with Session(engine) as s:
        first = lease_mod._transaction_id(s, assign=True)
        assert lease_mod._transaction_id(s, assign=False) == first
        s.execute(text("COMMIT"))
        assert lease_mod._transaction_id(s, assign=False) is None
        assert lease_mod._transaction_id(s, assign=True) != first


@pytest.mark.parametrize(("escape", "left"), [
    (lambda s: s.execute(text("COMMIT")), (1, 1)), (lambda s: s.connection().commit(), (1, 1)),
    (lambda s: s.execute(text("ROLLBACK")), (0, 0)), (lambda s: s.connection().rollback(), (0, 0)),
], ids=["raw commit", "connection commit", "raw rollback", "connection rollback"])
def test_pending_changes_are_not_sent_after_a_transaction_boundary(engine, monkeypatch, escape, left):
    """Unsupported misuse. What a commit already stored STAYS; the pending row is never sent."""
    lease = take(engine)

    def escape_leaving_a_change(s):
        escape(s)
        s.add(AuditLog(actor="t", action="after the boundary", detail={}))

    during_write(monkeypatch, escape_leaving_a_change)
    sent = statements(engine)
    with pytest.raises(FenceViolation, match="has ended"):
        store_batch_fenced(engine, lease, BATCH, series=SERIES)
    assert not [q for q in sent if AuditLog.__tablename__ in q]
    assert counts(engine) == left
    assert (row(engine).holder_id, row(engine).fencing_token) == ("holder-a", 1)  # ownership is untouched


def test_a_repeated_batch_updates_the_recorded_issue(engine):
    lease = take(engine)
    store_batch_fenced(engine, lease, BATCH, series=SERIES)
    store_batch_fenced(engine, lease, BATCH, series=SERIES)
    with Session(engine) as s:
        assert s.scalars(select(MarketDataIssue.occurrences)).all() == [2]


def test_the_final_check_reads_the_row_from_the_database(engine, monkeypatch):
    """Change the row behind the ORM's back, inside the same transaction: a cached object would not show it."""
    lease = take(engine)
    during_write(monkeypatch, lambda s: s.execute(text("UPDATE worker_lease SET fencing_token = fencing_token + 1")))
    with pytest.raises(LeaseLost):
        store_batch_fenced(engine, lease, BATCH, series=SERIES)
    assert counts(engine) == (0, 0)
    assert row(engine).fencing_token == 1  # that change was rolled back too


def test_an_autocommit_engine_is_still_fenced(postgres_db, quick, monkeypatch):
    engine = create_engine(postgres_db, isolation_level="AUTOCOMMIT")
    try:
        lease = take(engine)
        seen = []
        during_write(monkeypatch, lambda _s: seen.append(acquire(engine, MARKET_SYNC, "holder-b")))
        store_batch_fenced(engine, lease, BATCH, series=SERIES)
        assert seen == [AcquireRefusal.LOCK_TIMEOUT]
    finally:
        engine.dispose()


def test_a_missing_row_fails_closed_and_is_not_recreated(engine):
    lease = take(engine)
    with engine.begin() as c:
        c.execute(text("DELETE FROM worker_lease"))
    for call in (lambda: acquire(engine, MARKET_SYNC, "holder-b"), lambda: renew(engine, lease),
                 lambda: release(engine, lease), lambda: store_batch_fenced(engine, lease, BATCH, series=SERIES)):
        with pytest.raises(LeaseRowMissing):
            call()
    assert row(engine) is None and counts(engine) == (0, 0)


def test_an_unknown_lease_name_fails_closed(engine):
    with pytest.raises(LeaseRowMissing):
        acquire(engine, "something_else", "holder-a")


def test_token_overflow_fails_and_changes_nothing(engine):
    with engine.begin() as c:
        c.execute(text("UPDATE worker_lease SET fencing_token = 9223372036854775807"))
    with pytest.raises(DataError):
        acquire(engine, MARKET_SYNC, "holder-a")
    assert (row(engine).holder_id, row(engine).fencing_token) == (None, 9223372036854775807)
