"""The SQL journal (M5-G4-C-J6): a committed unit survives a reload, a failed write leaves memory and database equal,
and a second writer is refused. SQLite and (when configured) PostgreSQL via `migrated_db`."""
# ruff: noqa: E501, SLF001
from decimal import Decimal as D

import pytest
from sqlalchemy import func, select

from tests.conftest import NOW
from tests.test_paper_exchange_journal import BAR0, make, submit  # noqa: F401
from tests.test_paper_numeric import POL
from tradeplat.db import PaperJournalConflictRow, PaperJournalEntryRow, make_sessionmaker
from tradeplat.paper.exchange import PaperExchange
from tradeplat.paper.journal import GenesisIdentity, JournalError, StaleWriter
from tradeplat.paper.journal_sql import SqlJournal


def sql_make(cfg, url):
    sm = make_sessionmaker(url)
    g = GenesisIdentity(cfg.sha256, POL.fingerprint, D(10_000), "PAPER", D("0.1")).hash
    j = SqlJournal.open(sm, g)
    return PaperExchange(cfg, D(10_000), NOW, POL, journal=j), j, sm, g


def count(sm):
    with sm() as s:
        return s.scalar(select(func.count()).select_from(PaperJournalEntryRow))


def test_units_survive_a_reload_and_the_chain_still_verifies(cfg, migrated_db):
    ex, j, sm, g = sql_make(cfg, migrated_db)
    submit(ex)
    assert count(sm) == len(j.entries) >= 2
    again = SqlJournal.open(sm, g)
    assert again.entries == j.entries and again.epoch == j.epoch and again.verify() == []
    assert again._ids == j._ids and again._ordinals == j._ordinals


def test_a_failed_database_write_leaves_memory_equal_to_the_database(cfg, migrated_db):
    ex, j, sm, g = sql_make(cfg, migrated_db)
    n = len(j.entries)
    j._persist = lambda en: (_ for _ in ()).throw(RuntimeError("disk"))  # type: ignore[method-assign]
    with pytest.raises(RuntimeError):
        submit(ex)
    assert len(j.entries) == n == count(sm)


def test_a_lost_acknowledgement_is_already_durable(cfg, migrated_db):
    ex, j, sm, g = sql_make(cfg, migrated_db)
    j.lose_next_ack = True
    submit(ex)  # the exchange retries the identical unit after the lost acknowledgement (a replay)
    assert not j.lose_next_ack
    assert count(sm) == len(j.entries) and SqlJournal.open(sm, g).entries == j.entries


def test_a_second_writer_is_refused_and_a_foreign_genesis_cannot_open(cfg, migrated_db):
    ex, j, sm, g = sql_make(cfg, migrated_db)
    other = SqlJournal.open(sm, g)
    other.take_over(other.epoch)  # the second writer takes over; the first is now stale
    with pytest.raises(StaleWriter):
        submit(ex)
    with sm() as s:
        assert s.scalar(select(func.count()).select_from(PaperJournalConflictRow)) >= 1
    with pytest.raises(JournalError):
        SqlJournal.open(sm, "0" * 64)
