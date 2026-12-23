"""A database already at 0008 that holds journal evidence takes 0007 and 0009 without any of it changing (D-036)."""
from decimal import Decimal as D

from alembic import command
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.orm import sessionmaker

from tests.conftest import NOW
from tests.test_paper_exchange_journal import BAR0, submit
from tests.test_paper_numeric import POL, _bar
from tradeplat.db import alembic_config
from tradeplat.paper.exchange import PaperExchange
from tradeplat.paper.journal import GenesisIdentity
from tradeplat.paper.journal_sql import SqlJournal

JOURNAL = ("paper_journal_head", "paper_journal_entries", "paper_journal_evidence", "paper_journal_conflicts")
NETWORK = {"network_deployment", "network_policy_snapshot", "network_authorization", "network_authorization_event"}


def rows(url):
    engine = create_engine(url)
    with engine.connect() as c:
        out = {t: sorted(repr(tuple(r)) for r in c.execute(text(f"SELECT * FROM {t}"))) for t in JOURNAL}  # noqa: S608
    engine.dispose()
    return out


def revisions(url):
    engine = create_engine(url)
    with engine.connect() as c:
        found = set(c.execute(text("SELECT version_num FROM alembic_version")).scalars())
        tables = set(inspect(c).get_table_names())
    engine.dispose()
    return found, tables


def test_journal_evidence_survives_the_upgrade(cfg, empty_db):
    alembic = alembic_config(empty_db)
    command.upgrade(alembic, "0008")
    # make_sessionmaker refuses a database behind head, so write as the release whose head was 0008 did
    sm = sessionmaker(create_engine(empty_db), expire_on_commit=False)
    genesis = GenesisIdentity(cfg.sha256, POL.fingerprint, D(10_000), "PAPER", D("0.1")).hash
    ex = PaperExchange(cfg, D(10_000), NOW, POL, journal=SqlJournal.open(sm, genesis))
    submit(ex)
    ex.on_bar(_bar(0, *BAR0))
    before, head = rows(empty_db), ex.journal.head_hash
    found, tables = revisions(empty_db)
    assert found == {"0008"} and not NETWORK & tables and len(before["paper_journal_entries"]) > 1

    command.upgrade(alembic, "head")

    found, tables = revisions(empty_db)
    assert found == {"0009"} and NETWORK <= tables
    assert rows(empty_db) == before
    journal = SqlJournal.load(sm)
    assert journal is not None and journal.verify() == [] and journal.head_hash == head
    command.check(alembic)  # the models match the joined schema
