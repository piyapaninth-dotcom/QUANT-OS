"""Rebuilding a writing exchange from its journal (M5-G4-C-J8): the rebuilt exchange equals the live one, keeps trading
identically (same chain, hash for hash), keeps a halt, answers a retry exactly, and refuses anything inconsistent."""
# ruff: noqa: E501, SLF001
from dataclasses import replace
from decimal import Decimal as D

import pytest

from tests.test_paper_exchange_journal import BAR0, NOW, H, _bar, make, submit
from tests.test_paper_numeric import POL
from tests.test_paper_recovery import gen, tamper
from tradeplat.paper.journal import InMemoryJournal, JournalUnit, StaleWriter
from tradeplat.paper.rebuild import RebuildError, rebuild_exchange
from tradeplat.paper.recovery import reconstruct, state_verified

OPS = frozenset({"alice"})


def clone(j):
    c = InMemoryJournal(j.genesis)
    w = c.take_over(0)
    for en in j.entries:
        c.commit(en.unit, w)
    return c


def rebuilt(cfg, ex, j):
    return rebuild_exchange(clone(j), cfg, POL, participation=ex.participation, allowed=OPS)


def test_every_stage_rebuilds_to_the_same_state(cfg):
    ex, j = make(cfg)
    stages = [lambda: None, lambda: submit(ex), lambda: ex.on_bar(_bar(0, *BAR0)),
              lambda: ex.cancel("t-00000001:tp", action_id="c1", at=NOW + H, actor="ops"),
              lambda: ex.close_position("BTCUSDT", NOW + 2 * H, action_id="m1", actor="ops"),
              lambda: ex.on_bar(_bar(2, "100800", "101000", "100500", "100900")),
              lambda: ex.record_valuation({}, NOW + 3 * H, action_id="v1"),
              lambda: ex.halt(now=NOW + 4 * H)]
    for step in stages:
        step()
        r2 = rebuilt(cfg, ex, j)
        assert state_verified(reconstruct(r2.journal, gen(r2)), r2) == [] and r2.reconcile() == []
        assert (r2.cash, r2.halted, set(r2.orders), r2._peak) == (ex.cash, ex.halted, set(ex.orders), ex._peak)
        assert {k: (o.status, o.filled_qty, o.qty, o.price, o.active_from) for k, o in r2.orders.items()} == \
               {k: (o.status, o.filled_qty, o.qty, o.price, o.active_from) for k, o in ex.orders.items()}


def test_the_rebuilt_exchange_keeps_trading_identically(cfg):
    ex, j = make(cfg)
    submit(ex)
    ex.on_bar(_bar(0, *BAR0))  # entry filled, protective orders live
    r2 = rebuilt(cfg, ex, j)
    for e in (ex, r2):
        e.on_bar(_bar(1, "100800", "103500", "100700", "103200"))  # the take profit fills
        submit(e, trade="t-00000002")
        e.on_bar(_bar(2, "100800", "101000", "100500", "100900"))
    assert [en.entry_hash for en in r2.journal.entries] == [en.entry_hash for en in j.entries]
    assert r2.cash == ex.cash and r2.reconcile() == [] and ex.reconcile() == []
    assert len(ex.fills) == len(r2.fills) >= 2 and "t-00000002:entry" in r2.orders and len(j.entries) > 4


def test_a_retry_after_the_rebuild_returns_the_same_decision(cfg):
    ex, j = make(cfg)
    d, _ = submit(ex)
    r2 = rebuilt(cfg, ex, j)
    d2, o2 = submit(r2)
    assert d2 == d and o2 is r2.orders["t-00000001:entry"]
    assert len(r2.journal.entries) == len(j.entries)  # a retry writes nothing


def test_a_halt_survives_the_rebuild(cfg):
    ex, j = make(cfg)
    submit(ex)
    ex.halt(now=NOW + H)
    r2 = rebuilt(cfg, ex, j)
    assert r2.halted and r2.entries_blocked


def test_a_rejected_submission_rebuilds(cfg):
    ex, j = make(cfg)
    submit(ex)
    d, o = submit(ex, trade="t-00000002")  # a second pending entry on the same symbol is rejected
    assert o is None
    r2 = rebuilt(cfg, ex, j)
    assert r2.risk_events == ex.risk_events and r2._submissions["t-00000002"].decision == d


def test_tampered_history_wrong_configuration_and_empty_journal_are_refused(cfg):
    ex, j = make(cfg)
    submit(ex)
    bad = clone(j)
    tamper(bad, 1, lambda ev: ev[1:])
    with pytest.raises(RebuildError):
        rebuild_exchange(bad, cfg, POL, participation=ex.participation, allowed=OPS)
    with pytest.raises(RebuildError) as e:
        rebuild_exchange(clone(j), cfg, POL, participation=D("0.2"), allowed=OPS)  # another genesis identity
    assert "genesis:identity_mismatch" in e.value.problems
    with pytest.raises(RebuildError):
        rebuild_exchange(InMemoryJournal(j.genesis), cfg, POL, participation=ex.participation, allowed=OPS)
    assert bad.epoch == 1  # a refused rebuild never takes the writer epoch


def test_a_stale_original_writer_cannot_write_after_a_rebuild(cfg):
    ex, j = make(cfg)
    submit(ex)
    r2 = rebuild_exchange(j, cfg, POL, participation=ex.participation, allowed=OPS)  # same journal object: takes over
    with pytest.raises(StaleWriter):
        submit(ex, trade="t-00000003")
    assert r2.journal is j and "t-00000003:entry" not in ex.orders


def test_a_restart_from_the_database_rebuilds_and_keeps_writing(cfg, migrated_db):
    from tests.test_paper_journal_sql import sql_make
    from tradeplat.paper.journal_sql import SqlJournal
    ex, j, sm, g = sql_make(cfg, migrated_db)
    submit(ex)
    ex.on_bar(_bar(0, *BAR0))
    back = SqlJournal.open(sm, g)  # the process "restarts": nothing but the database remains
    r2 = rebuild_exchange(back, cfg, POL, participation=ex.participation, allowed=OPS)
    assert r2.reconcile() == [] and r2.cash == ex.cash and set(r2.orders) == set(ex.orders)
    r2.on_bar(_bar(1, "100800", "103500", "100700", "103200"))  # keeps writing into the database
    final = SqlJournal.open(sm, g)
    assert final.entries == r2.journal.entries and final.verify() == [] and len(final.entries) > len(j.entries)


# ---- P1 hardening: operator allow-list, versioning, and every state the rebuild must carry --------------------------
def same_state(ex, r2):
    view = lambda e: ({k: (o.status, o.filled_qty, o.qty, o.price, o.active_from, o.terminal_reason, o.residual_qty)  # noqa: E731
                       for k, o in e.orders.items()}, e.halted, e.integrity_blocked, e.cash, e._peak,
                      [g.gap_id for g in e.bar_gaps], list(e.reporting_failures), list(e.risk_events),
                      dict(e._marks), dict(e._checkpoint), e._cleared)
    assert view(r2) == view(ex)
    assert r2.reconcile() == [p for p in ex.reconcile()]


def rebuild_as(cfg, ex, j, allowed):
    return rebuild_exchange(clone(j), cfg, POL, participation=ex.participation, allowed=allowed)


def test_a_resume_by_someone_outside_the_allow_list_never_lifts_a_halt_on_rebuild(cfg):
    from tests.test_paper_operator import OPS as OPERATORS
    from tests.test_paper_operator import halted, resume
    ex, j = halted(cfg)
    assert rebuild_as(cfg, ex, j, OPERATORS).halted
    resume(ex)  # alice is on the list
    assert not rebuild_as(cfg, ex, j, OPERATORS).halted
    for allowed in (frozenset({"bob"}), frozenset()):  # the same history, read with another list (or nobody)
        with pytest.raises(RebuildError) as e:
            rebuild_as(cfg, ex, j, allowed)
        assert any(p.startswith("operator:unauthorized") for p in e.value.problems)
    with pytest.raises(TypeError):
        rebuild_exchange(clone(j), cfg, POL, participation=ex.participation)  # type: ignore[call-arg]


def test_an_integrity_block_its_clearance_and_the_resume_survive_rebuilds(cfg):
    from tests.test_paper_operator import OPS as OPERATORS
    from tests.test_paper_operator import fail_integrity, halted, resume
    ex, j = halted(cfg)
    fid = fail_integrity(ex, j)
    r1 = rebuild_as(cfg, ex, j, OPERATORS)
    assert r1.integrity_blocked and r1.halted and r1.entries_blocked
    same_state(ex, r1)
    seq, fp, _ = ex.authorization_basis(OPERATORS)
    ex.clear_integrity(actor="alice", allowed=OPERATORS, action_id="c1", at=NOW + 2 * H, reason="examined",
                       bound_seq=seq, state_fingerprint=fp, examined=(fid,))
    r2 = rebuild_as(cfg, ex, j, OPERATORS)
    assert not r2.integrity_blocked and r2.halted
    same_state(ex, r2)
    resume(ex, action="r9")
    r3 = rebuild_as(cfg, ex, j, OPERATORS)
    assert not r3.halted and not r3.entries_blocked
    same_state(ex, r3)


def test_a_record_of_the_old_format_or_an_old_schema_is_refused_cleanly(cfg):
    ex, j = make(cfg)
    submit(ex)
    old = InMemoryJournal(j.genesis)  # same genesis, but the submission record has the 12 old fields
    w = old.take_over(0)
    for en in j.entries:
        evidence = tuple(replace(ev, record=ev.record[:12]) if ev.stream == "submission" else ev for ev in en.unit.evidence)
        old.commit(JournalUnit(en.unit.unit_type, en.unit.unit_key, evidence), w)
    with pytest.raises(RebuildError) as e:
        rebuild_exchange(old, cfg, POL, participation=ex.participation, allowed=OPS)
    assert e.value.problems == ["evidence:unreadable"]
    schema1 = replace(gen(ex), schema=1)  # a journal created under schema 1 has another genesis identity
    other = InMemoryJournal(schema1.hash)
    w = other.take_over(0)
    for en in j.entries:
        other.commit(en.unit, w)
    with pytest.raises(RebuildError) as e:
        rebuild_exchange(other, cfg, POL, participation=ex.participation, allowed=OPS)
    assert "genesis:identity_mismatch" in e.value.problems


def test_gaps_partial_fills_expiry_and_a_numeric_halt_rebuild_and_keep_going(cfg, monkeypatch):
    import tradeplat.paper.exchange as exmod
    from tests.test_paper_halt_events import _numeric_boom
    from tradeplat.core.config import TradingMode  # noqa: F401
    from tradeplat.paper.fills import OrderType
    from tradeplat.paper.numeric import NumericError

    # partial fill: the bar can only take a sliver; the rest is filled after the rebuild
    ex, j = make(cfg)
    submit(ex, kind=OrderType.MARKET)
    ex.on_bar(_bar(0, *BAR0, v="0.05"))
    assert ex.orders["t-00000001:entry"].status.value == "PARTIALLY_FILLED"
    r2 = rebuilt(cfg, ex, j)
    same_state(ex, r2)
    for e in (ex, r2):
        e.on_bar(_bar(1, "100800", "101000", "100500", "100900"))
    assert [en.entry_hash for en in r2.journal.entries] == [en.entry_hash for en in j.entries]
    same_state(ex, r2)

    # a missing-bar gap is journaled and restored
    ex, j = make(cfg)
    submit(ex)
    ex.on_bar(_bar(0, "101000", "102000", "100500", "101500"))
    ex.on_bar(_bar(3, "101000", "102000", "100500", "101500"))
    assert len(ex.bar_gaps) == 1
    same_state(ex, rebuilt(cfg, ex, j))

    # expiry: the limit entry never touched; the next bar opens at its expiry
    ex, j = make(cfg)
    submit(ex, expires_at=NOW + H)
    ex.on_bar(_bar(0, "101000", "102000", "100500", "101500"))
    ex.on_bar(_bar(1, "101000", "102000", "100500", "101500"))
    assert ex.orders["t-00000001:entry"].status.value == "EXPIRED"
    r2 = rebuilt(cfg, ex, j)
    same_state(ex, r2)
    assert r2.orders["t-00000001:entry"].expires_at == ex.orders["t-00000001:entry"].expires_at

    # numeric halt: rolled back, halted, journaled
    ex, j = make(cfg)
    submit(ex)
    monkeypatch.setattr(exmod, "Fill", _numeric_boom)
    with pytest.raises(NumericError):
        ex.on_bar(_bar(0, *BAR0))
    monkeypatch.undo()
    assert ex.halted
    r2 = rebuilt(cfg, ex, j)
    assert r2.halted
    same_state(ex, r2)
