"""Rebuilding a writing exchange from its journal (M5-G4-C-J8): the rebuilt exchange equals the live one, keeps trading
identically (same chain, hash for hash), keeps a halt, answers a retry exactly, and refuses anything inconsistent."""
# ruff: noqa: E501, SLF001
from decimal import Decimal as D

import pytest

from tests.test_paper_exchange_journal import BAR0, NOW, H, _bar, make, submit
from tests.test_paper_numeric import POL
from tests.test_paper_recovery import gen, tamper
from tradeplat.paper.journal import InMemoryJournal, StaleWriter
from tradeplat.paper.rebuild import RebuildError, rebuild_exchange
from tradeplat.paper.recovery import reconstruct, state_verified


def clone(j):
    c = InMemoryJournal(j.genesis)
    w = c.take_over(0)
    for en in j.entries:
        c.commit(en.unit, w)
    return c


def rebuilt(cfg, ex, j):
    return rebuild_exchange(clone(j), cfg, POL, participation=ex.participation)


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
        rebuild_exchange(bad, cfg, POL, participation=ex.participation)
    with pytest.raises(RebuildError) as e:
        rebuild_exchange(clone(j), cfg, POL, participation=D("0.2"))  # another genesis identity
    assert "genesis:identity_mismatch" in e.value.problems
    with pytest.raises(RebuildError):
        rebuild_exchange(InMemoryJournal(j.genesis), cfg, POL, participation=ex.participation)
    assert bad.epoch == 1  # a refused rebuild never takes the writer epoch


def test_a_stale_original_writer_cannot_write_after_a_rebuild(cfg):
    ex, j = make(cfg)
    submit(ex)
    r2 = rebuild_exchange(j, cfg, POL, participation=ex.participation)  # same journal object: takes over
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
    r2 = rebuild_exchange(back, cfg, POL, participation=ex.participation)
    assert r2.reconcile() == [] and r2.cash == ex.cash and set(r2.orders) == set(ex.orders)
    r2.on_bar(_bar(1, "100800", "103500", "100700", "103200"))  # keeps writing into the database
    final = SqlJournal.open(sm, g)
    assert final.entries == r2.journal.entries and final.verify() == [] and len(final.entries) > len(j.entries)
