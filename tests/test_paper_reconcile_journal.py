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

COMPARED = ("journal: ledger_", "journal: fills_", "journal: live_")  # numeric journal comparisons


def has(problems, *texts):
    return any(t in p for p in problems for t in texts)


def test_clean_histories_reconcile_clean(cfg):
    for ex in (_setup(cfg)[0], _held(cfg)[0], history(cfg)):
        assert ex.reconcile() == []
    ex, _ = _held(cfg)
    ex.close_position("BTCUSDT", _bar(1, *ENTRY_BAR).open_time, action_id=str(_bar(1, *ENTRY_BAR).open_time), actor="t")
    ex.on_bar(_bar(1, *ENTRY_BAR))
    assert ex.reconcile() == []


def test_a_deleted_journal_entry_is_named_even_though_the_journal_is_unverified(cfg):
    ex = history(cfg)
    del ex.ledger.entries[1]
    p = ex.reconcile()
    assert "journal: fill_without_entry" in p and "journal: comparison_skipped" in p
    assert not has(p, *COMPARED)  # no numeric journal comparison on an unverified journal


def test_an_internally_valid_orphan_journal_fill_is_still_found(cfg):
    ex = history(cfg)
    e = ex.ledger.entries[1]
    fake = replace(e, entry_id="x:orphan", meta=edit_meta(e, fill_id="x:orphan").meta)
    ex.ledger.entries.append(fake)
    ex.ledger._by_id[fake.entry_id] = fake
    p = ex.reconcile()
    assert "journal: entry_without_fill" in p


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
    assert "journal: entry_order_differs" in p and has(p, "journal: ")


def test_wrong_cash_line_is_a_journal_problem_and_not_a_numeric_comparison(cfg):
    ex = history(cfg)
    e = ex.ledger.entries[1]
    lines = tuple(Line(CASH, credit=x.credit - 1) if x.account == CASH else x for x in e.lines)
    ex.ledger.entries[1] = replace(e, lines=lines)
    p = ex.reconcile()
    assert has(p, "journal: unbalanced_entry@1") or has(p, "journal: cash_wrong@1")
    assert not has(p, *COMPARED) and p[-1] == "journal: comparison_skipped"


def test_legacy_entry_without_evidence_is_reported(cfg):
    ex = history(cfg)
    ex.ledger.entries[1] = replace(ex.ledger.entries[1], meta=())
    assert has(ex.reconcile(), "journal: missing_provenance@1")


def test_a_tampered_fill_disagrees_with_its_entry_and_with_the_journal_figures(cfg):
    ex = history(cfg)
    ex.fills[0] = replace(ex.fills[0], price=ex.fills[0].price + 1)
    p = ex.reconcile()
    assert "journal: entry_fill_disagree" in p and "journal: fills_cash_mismatch" in p


def test_a_corrupted_live_position_is_compared_with_the_journal(cfg):
    ex, _ = _held(cfg)
    ex.positions["BTCUSDT"].lifecycle_id = "other"
    p = ex.reconcile()
    assert "journal: live_position_mismatch" in p and not has(p, "journal: fills_")
    ex.positions["BTCUSDT"].lifecycle_id = "t-00000001:entry"
    ex.positions["BTCUSDT"].qty += 1
    assert "journal: live_position_mismatch" in ex.reconcile()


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
    assert "journal: fills_position_mismatch" in ex.reconcile()
    ex = history(cfg)
    ex.fills[0] = replace(ex.fills[0], fee=ex.fills[0].fee + 1)
    assert "journal: fills_allocated_entry_fees_mismatch" in ex.reconcile()


# ---- corrupted fills: findings instead of exceptions (M5-G3-D-C-C-B) -----------------------------------------------
import pytest  # noqa: E402

from tradeplat.paper.exchange import Side  # noqa: E402
from tradeplat.paper.numeric import NumericPolicy  # noqa: E402

BAD = "fills: invalid_fill_values"
FAILED = "fills: replay_failed"


def corrupt(ex, i=0, **kw):
    ex.fills[i] = replace(ex.fills[i], **kw)
    return ex.reconcile()


def no_fill_economics(p):
    return not any(x.startswith("journal: fills_") or x.startswith("journal: entry and fill") for x in p)


@pytest.mark.parametrize("kw", [
    dict(qty=D(0)), dict(qty=D(-1)), dict(price=D(0)), dict(price=D(-5)), dict(qty="0.01"), dict(price=D("NaN")),
    dict(qty=D("Infinity")), dict(side="BUY"), dict(fee=D(-1)), dict(fee="1"), dict(fee=D("NaN")), dict(symbol=""),
    dict(symbol=7), dict(order_id=None)])
def test_nonsense_fill_values_are_reported_not_raised(cfg, kw):
    ex = history(cfg)
    p = corrupt(ex, **kw)
    assert BAD in p and FAILED not in p and no_fill_economics(p)
    assert not any("journal:" in x and "replay incomplete" in x for x in p)  # the journal itself is still clean


def test_oversell_and_overflow_fail_the_replay_with_one_fixed_finding(cfg):
    ex = history(cfg)
    p = corrupt(ex, -1, qty=ex.fills[-1].qty + 1)
    assert FAILED in p and BAD not in p and no_fill_economics(p)
    ex = history(cfg)
    assert FAILED in corrupt(ex, 0, price=D("1e30"))


def test_journal_versus_ledger_and_live_still_run_when_the_journal_verified(cfg):
    ex, _ = _held(cfg)
    ex.fills[0] = replace(ex.fills[0], qty=D(-1))
    ex.positions["BTCUSDT"].qty += 1  # live disagrees with the (verified) journal
    p = ex.reconcile()
    assert BAD in p and "journal: live_position_mismatch" in p and "journal: fills_position_mismatch" not in p


def test_structure_is_still_matched_when_fills_are_corrupt(cfg):
    ex = history(cfg)
    del ex.ledger.entries[1]
    p = corrupt(ex, 0, qty=D(0))
    assert BAD in p and "journal: fill_without_entry" in p
    ex = history(cfg)
    ex.fills[0] = replace(ex.fills[0], qty=D(0))
    ex.fills.append(ex.fills[0])
    assert "fills: duplicate_fill_id" in ex.reconcile()
    ex = history(cfg)
    ex.fills[0] = replace(ex.fills[0], fill_id=5)
    p = ex.reconcile()
    assert "fills: invalid_fill_identity" in p and BAD in p


def test_both_histories_corrupt(cfg):
    ex = history(cfg)
    ex.ledger.entries[1] = replace(ex.ledger.entries[1], meta=())
    p = corrupt(ex, 0, qty=D(0))
    assert BAD in p and has(p, "journal: missing_provenance@1") and no_fill_economics(p)


def test_corrupt_fill_findings_are_fixed_text_and_state_is_untouched(cfg):
    ex = history(cfg)
    ex.fills[0] = replace(ex.fills[0], qty=D("-7.77"), price=D("123456.789"))
    before = (list(ex.ledger.entries), list(ex.fills), {k: vars(v).copy() for k, v in ex.positions.items()}, ex.cash)
    p = ex.reconcile()
    assert (list(ex.ledger.entries), list(ex.fills), {k: vars(v).copy() for k, v in ex.positions.items()},
            ex.cash) == before
    text = "\n".join(x for x in p if x.startswith("fills:"))
    assert "7.77" not in text and "123456" not in text and ex.fills[0].fill_id not in text


@pytest.mark.parametrize("exc", [RuntimeError, KeyboardInterrupt])
def test_unexpected_exceptions_still_propagate(cfg, monkeypatch, exc):
    ex = history(cfg)

    def boom(*a, **k):
        raise exc("x")
    monkeypatch.setattr(NumericPolicy, "removed_cost", boom)
    with pytest.raises(exc):
        ex.reconcile()


def test_a_valid_side_enum_value_is_accepted(cfg):
    assert Side.BUY in (f.side for f in history(cfg).fills) and history(cfg).reconcile() == []


def test_only_a_numeric_error_from_the_fill_replay_is_turned_into_a_finding(cfg, monkeypatch):
    ex = history(cfg)

    def boom(problems):
        raise RuntimeError("programming error")
    monkeypatch.setattr(ex, "_replay_fills", boom)
    with pytest.raises(RuntimeError):
        ex.reconcile()


def test_live_state_checks_survive_a_failed_fill_replay(cfg):
    ex, _ = _held(cfg)
    ex.fills[0] = replace(ex.fills[0], qty=D(0))
    ex.positions["BTCUSDT"].cost += 5  # the ledger asset balance no longer equals the live cost
    p = ex.reconcile()
    assert BAD in p and "ledger: asset_cost_mismatch" in p


@pytest.mark.parametrize("kw", [dict(fill_id=""), dict(order_id=""), dict(symbol=""), dict(fill_id=None),
                                dict(order_id=3), dict(symbol=b"BTC")])
def test_identity_fields_must_be_nonempty_strings(cfg, kw):
    ex = history(cfg)
    p = corrupt(ex, **kw)
    assert BAD in p or "fills: invalid_fill_identity" in p
    assert FAILED not in p and no_fill_economics(p)


def test_duplicate_malformed_identities_are_reported_without_exceptions(cfg):
    ex = history(cfg)
    ex.fills[0] = replace(ex.fills[0], fill_id="")
    ex.fills.append(ex.fills[0])
    p = ex.reconcile()
    assert BAD in p and "fills: duplicate_fill_id" in p


def test_malformed_fills_never_reach_the_replay_but_a_valid_oversell_does(cfg, monkeypatch):
    ex = history(cfg)
    called = []
    real = ex._replay_fills
    monkeypatch.setattr(ex, "_replay_fills", lambda problems: called.append(1) or real(problems))
    corrupt(ex, order_id="")
    assert called == []
    ex = history(cfg)
    real = ex._replay_fills
    monkeypatch.setattr(ex, "_replay_fills", lambda problems: called.append(2) or real(problems))
    assert FAILED in corrupt(ex, -1, qty=ex.fills[-1].qty + 1) and called == [2]
