"""Portfolio projection (M7 step 2a): every number is checked against the fills, not against the code under test."""
from dataclasses import replace
from decimal import Decimal as D
from decimal import Inexact, Rounded, localcontext

import pytest
from sqlalchemy.orm import Session

from tests.conftest import NOW
from tests.test_paper_exchange_journal import BAR0, H, submit
from tests.test_paper_journal_sql import sql_make
from tests.test_paper_numeric import POL, _bar
from tradeplat.paper.journal import InMemoryJournal
from tradeplat.paper.journal_sql import SqlJournal
from tradeplat.paper.portfolio import portfolio_view
from tradeplat.paper.readmodel import UntrustedJournal


def view(j, cfg, now=NOW + H, policy=POL):
    return portfolio_view(j, cfg, policy, participation=D("0.1"), allowed=frozenset(), now=now)


def test_open_position_matches_the_fills_and_reads_change_nothing(cfg, migrated_db):
    ex, j, *_ = sql_make(cfg, migrated_db)
    submit(ex)
    before = view(j, cfg)
    assert before["cash"] == "10000" and before["positions"] == [] and D(before["reserved_cash"]) > 0
    assert D(before["available_cash"]) == D("10000") - D(before["reserved_cash"])
    assert before["exposure"] == "0" and before["valuation"] == "current"
    ex.on_bar(_bar(0, *BAR0))
    stored = j.epoch, j.head_hash, len(j.entries)
    v = view(j, cfg, now=NOW + 2 * H)
    assert (j.epoch, j.head_hash, len(j.entries)) == stored
    buys = ex.fills
    qty, gross = sum(f.qty for f in buys), sum(f.qty * f.price for f in buys)
    fees = sum(f.fee for f in buys)
    (pos,) = v["positions"]
    mark = D(pos["mark"]["price"])
    assert mark == D(BAR0[3]) and D(pos["qty"]) == qty and D(pos["cost"]) == gross
    assert D(v["cash"]) == D(10_000) - gross - fees and D(v["fees_total"]) == fees
    assert D(v["equity"]) == D(v["cash"]) + qty * mark and D(v["unrealized_pnl"]) == qty * mark - gross
    assert D(v["realized_pnl_gross"]) == 0 and D(v["realized_pnl_net"]) == -fees
    assert 0 <= qty * mark / D(v["equity"]) - D(v["exposure"]) < D("0.000001")
    assert v["concentration"] == v["exposure"] == pos["allocation"]
    assert v["provenance"]["journal_seq"] == len(j.entries)
    with localcontext() as c:
        c.prec, c.traps[Inexact], c.traps[Rounded] = 3, True, True
        assert view(j, cfg, now=NOW + 2 * H) == v
    assert view(j, cfg, now=NOW + 500 * H)["valuation"] == "stale"


def test_closed_position_realizes_the_cash_difference(cfg, migrated_db):
    ex, j, *_ = sql_make(cfg, migrated_db)
    submit(ex)
    ex.on_bar(_bar(0, *BAR0))
    ex.close_position("BTCUSDT", NOW + 2 * H, action_id="m1", actor="ops")
    ex.on_bar(_bar(2, "100800", "101000", "100500", "100900"))
    v = view(j, cfg, now=NOW + 3 * H)
    assert v["positions"] == [] and v["equity"] == v["cash"]
    assert D(v["realized_pnl_net"]) == D(v["cash"]) - D(10_000)


def test_anything_unverified_is_refused(cfg, migrated_db):
    ex, j, *_ = sql_make(cfg, migrated_db)
    submit(ex)
    other = replace(POL, quote_quantum=D("1e-6"))
    with pytest.raises(UntrustedJournal):
        view(j, cfg, policy=other)  # not the policy this journal was written under
    j.entries[-1] = replace(j.entries[-1], entry_hash="0" * 64)
    with pytest.raises(UntrustedJournal):
        view(j, cfg)


def test_a_rehashed_but_inconsistent_journal_is_refused(cfg, migrated_db):
    """Every hash is valid, only the money is wrong: a fill price that the ledger does not agree with."""
    ex, j, *_ = sql_make(cfg, migrated_db)
    submit(ex)
    ex.on_bar(_bar(0, *BAR0))
    forged = InMemoryJournal(j.genesis)
    changed = 0
    for en in j.entries:
        evidence = []
        for ev in en.unit.evidence:
            if ev.stream == "fill":
                rec = list(ev.record)
                rec[6], changed = str(D(rec[6]) + 1), changed + 1
                ev = replace(ev, record=tuple(rec))
            evidence.append(ev)
        forged.commit(replace(en.unit, evidence=tuple(evidence)), forged.epoch)
    assert changed and forged.verify() == []
    with pytest.raises(UntrustedJournal):
        view(forged, cfg, now=NOW + 2 * H)


def test_a_load_sees_one_snapshot_while_a_writer_commits(cfg, migrated_db, monkeypatch):
    if not migrated_db.startswith("postgresql"):
        pytest.skip("needs PostgreSQL: SQLite has no REPEATABLE READ")
    ex, j, sm, _ = sql_make(cfg, migrated_db)
    n, plain = len(j.entries), Session.scalars

    def commit_between_head_and_entries(self, *a, **k):
        monkeypatch.setattr(Session, "scalars", plain)
        ex.record_valuation({}, NOW, action_id="v1")
        return plain(self, *a, **k)

    monkeypatch.setattr(Session, "scalars", commit_between_head_and_entries)
    assert len(SqlJournal.load(sm).entries) == n
    assert len(SqlJournal.load(sm).entries) == n + 1
