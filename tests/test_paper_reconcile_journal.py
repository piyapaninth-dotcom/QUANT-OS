"""reconcile() with the independent journal replay (M5-G3-D-C-B): identity checks always run, economics only when the
journal verified, and every message is fixed text."""
from dataclasses import replace
from decimal import Decimal as D

import tradeplat.paper.exchange as mod
from tests.test_journal_replay import edit_meta, history
from tests.test_paper_lifecycle import _held
from tests.test_paper_numeric import _bar, _setup
from tests.test_paper_regression import ENTRY_BAR
from tradeplat.paper.ledger import CASH, Line


def has(problems, text):
    return any(text in p for p in problems)


def test_clean_histories_reconcile_clean(cfg):
    for ex in (_setup(cfg)[0], _held(cfg)[0], history(cfg)):
        assert ex.reconcile() == []
    ex, _ = _held(cfg)
    ex.close_position("BTCUSDT", _bar(1, *ENTRY_BAR).open_time, D("0.001"))
    ex.on_bar(_bar(1, *ENTRY_BAR))
    assert ex.reconcile() == []


def test_a_deleted_journal_entry_is_named_even_though_the_journal_is_unverified(cfg):
    ex = history(cfg)
    del ex.ledger.entries[1]
    p = ex.reconcile()
    assert "journal: fill without entry" in p and "journal: economic comparison skipped, journal not verified" in p
    assert not has(p, "journal vs")  # no numeric journal comparison on an unverified journal


def test_an_internally_valid_orphan_journal_fill_is_still_found(cfg):
    ex = history(cfg)
    e = ex.ledger.entries[1]
    fake = replace(e, entry_id="x:orphan", meta=edit_meta(e, fill_id="x:orphan").meta)
    ex.ledger.entries.append(fake)
    ex.ledger._by_id[fake.entry_id] = fake
    p = ex.reconcile()
    assert "journal: entry without fill" in p


def test_duplicate_and_conflicting_fill_ids(cfg):
    ex = history(cfg)
    ex.fills.append(ex.fills[0])
    assert "fills: duplicate_fill_id" in ex.reconcile()
    ex.fills[-1] = replace(ex.fills[0], price=ex.fills[0].price + 1)
    p = ex.reconcile()
    assert "fills: conflicting_fill_id" in p and "fills: duplicate_fill_id" not in p


def test_duplicate_and_conflicting_journal_entries(cfg):
    ex = history(cfg)
    ex.ledger.entries.append(ex.ledger.entries[1])
    assert has(ex.reconcile(), "journal: duplicate_entry_id@")
    ex.ledger.entries[-1] = replace(ex.ledger.entries[1], memo="other")
    assert has(ex.reconcile(), "journal: conflicting_entry_id@")


def test_reordered_journal_entries(cfg):
    ex = history(cfg)
    es = ex.ledger.entries
    es[1], es[2] = es[2], es[1]
    p = ex.reconcile()
    assert "journal: entry order differs from fill order" in p and has(p, "journal: ")


def test_wrong_cash_line_is_a_journal_problem_and_not_a_numeric_comparison(cfg):
    ex = history(cfg)
    e = ex.ledger.entries[1]
    lines = tuple(Line(CASH, credit=x.credit - 1) if x.account == CASH else x for x in e.lines)
    ex.ledger.entries[1] = replace(e, lines=lines)
    p = ex.reconcile()
    assert has(p, "journal: unbalanced_entry@1") or has(p, "journal: cash_wrong@1")
    assert not has(p, "journal vs") and p[-1] == "journal: economic comparison skipped, journal not verified"


def test_legacy_entry_without_evidence_is_reported(cfg):
    ex = history(cfg)
    ex.ledger.entries[1] = replace(ex.ledger.entries[1], meta=())
    assert has(ex.reconcile(), "journal: missing_provenance@1")


def test_a_tampered_fill_disagrees_with_its_entry_and_with_the_journal_figures(cfg):
    ex = history(cfg)
    ex.fills[0] = replace(ex.fills[0], price=ex.fills[0].price + 1)
    p = ex.reconcile()
    assert "journal: entry and fill disagree" in p and "journal vs fills: cash" in p


def test_a_corrupted_live_position_is_compared_with_the_journal(cfg):
    ex, _ = _held(cfg)
    ex.positions["BTCUSDT"].lifecycle_id = "other"
    p = ex.reconcile()
    assert "journal vs live: position" in p and not has(p, "journal vs fills")
    ex.positions["BTCUSDT"].lifecycle_id = "t-00000001:entry"
    ex.positions["BTCUSDT"].qty += 1
    assert "journal vs live: position" in ex.reconcile()


def test_messages_are_fixed_text(cfg):
    ex = history(cfg)
    ids = [e.entry_id for e in ex.ledger.entries[1:]]
    ex.ledger.entries.append(ex.ledger.entries[1])
    ex.fills.append(ex.fills[0])
    ex.ledger.entries[2] = replace(ex.ledger.entries[2], memo="SECRET-MEMO")
    text = "\n".join(p for p in ex.reconcile() if p.startswith(("journal", "fills")))
    assert "SECRET-MEMO" not in text and not any(i in text for i in ids)


def test_reconcile_does_not_change_exchange_state(cfg):
    ex = history(cfg)
    ex.ledger.entries[1] = replace(ex.ledger.entries[1], meta=())
    before = (list(ex.ledger.entries), list(ex.fills), {k: vars(v).copy() for k, v in ex.positions.items()}, ex.cash)
    ex.reconcile()
    assert (list(ex.ledger.entries), list(ex.fills), {k: vars(v).copy() for k, v in ex.positions.items()},
            ex.cash) == before


def test_rollback_and_retry_leave_reconcile_clean(cfg, monkeypatch):
    ex, _ = _setup(cfg)
    real = mod.Fill
    monkeypatch.setattr(mod, "Fill", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("x")))
    try:
        ex.on_bar(_bar(0, *ENTRY_BAR))
    except RuntimeError:
        pass
    monkeypatch.setattr(mod, "Fill", real)
    assert ex.reconcile() == []
    ex.on_bar(_bar(0, *ENTRY_BAR))
    assert ex.reconcile() == []


def test_tampered_fill_quantity_and_fee_show_up_against_the_journal(cfg):
    ex = history(cfg)
    ex.fills[-1] = replace(ex.fills[-1], qty=ex.fills[-1].qty - D("0.001"))
    assert "journal vs fills: position" in ex.reconcile()
    ex = history(cfg)
    ex.fills[0] = replace(ex.fills[0], fee=ex.fills[0].fee + 1)
    assert "journal vs fills: allocated entry fees" in ex.reconcile()
