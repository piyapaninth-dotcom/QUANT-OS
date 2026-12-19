"""reconcile() reports a corrupted stored ledger amount as one fixed finding and keeps independent checks (C2-C)."""
from decimal import ROUND_DOWN, Inexact, Rounded, localcontext
from decimal import Decimal as D

import pytest

import tradeplat.paper.exchange as exm
from tests.test_journal_replay import edit_line, history, mutate
from tradeplat.paper.ledger import CAPITAL, CASH, FEES, REALIZED, LedgerError

BAD = [D("NaN"), D("sNaN"), D("Infinity"), 1.5, 7, True, D("0.0000000000000000001"), D("1" * 21)]
ACCOUNTS = [(CASH, "credit", 1), (FEES, "debit", 1), (REALIZED, "credit", 2), ("ASSET:BTCUSDT", "debit", 1),
            (CAPITAL, "credit", 0)]


def corrupt(ex, index, account, side, bad):
    es = ex.ledger.entries
    es[index] = mutate(es, index, lines=edit_line(es[index], account, **{side: bad}).lines)[index]


@pytest.mark.parametrize("bad", BAD, ids=repr)
@pytest.mark.parametrize(("account", "side", "index"), ACCOUNTS)
def test_an_invalid_stored_amount_is_one_fixed_finding(cfg, bad, account, side, index):
    ex = history(cfg)
    corrupt(ex, index, account, side, bad)
    out = ex.reconcile()
    assert out.count("ledger: invalid_amount") == 1 and "ledger: unbalanced" not in out
    assert not any(c in " ".join(out) for c in ("NaN", "BTCUSDT", "Infinity"))
    assert not any(p.startswith(("fills:", "positions:")) for p in out)  # valid fills still match live positions


def test_no_ledger_comparison_runs_on_untrusted_totals(cfg):
    ex = history(cfg)
    corrupt(ex, 1, CASH, "credit", D("NaN"))
    out = ex.reconcile()
    assert not any(p.startswith(("ledger: asset", "fills: cash", "fills: fee_total")) or "ledger_" in p for p in out)
    assert "journal: comparison_skipped" in out and any(p.startswith("journal: amount_invalid@1") for p in out)


def test_an_invalid_ledger_with_corrupt_fills_reports_both(cfg):
    ex = history(cfg)
    corrupt(ex, 1, CASH, "credit", D("NaN"))
    object.__setattr__(ex.fills[0], "qty", D(-1))
    out = ex.reconcile()
    assert "ledger: invalid_amount" in out and "fills: invalid_fill_values" in out


def test_structural_matching_still_runs(cfg):
    ex = history(cfg)
    corrupt(ex, 1, CASH, "credit", D("NaN"))
    ex.fills.pop(0)
    assert "journal: entry_without_fill" in ex.reconcile()


def test_a_valid_but_unbalanced_ledger_is_not_invalid_amount(cfg):
    ex = history(cfg)
    corrupt(ex, 1, CASH, "credit", D(3))
    out = ex.reconcile()
    assert "ledger: unbalanced" in out and "ledger: invalid_amount" not in out


def test_the_view_is_immutable_complete_and_exact_under_a_coarse_context(cfg):
    ex = history(cfg)
    with localcontext() as c:
        c.prec, c.rounding = 3, ROUND_DOWN
        c.traps[Inexact] = c.traps[Rounded] = True
        view = ex._ledger_view()
        assert ex.reconcile() == []
    assert view is not None and view.balanced
    assert [a for a, _ in view.accounts] == sorted({x.account for e in ex.ledger.entries for x in e.lines})
    assert view.balance(REALIZED) == ex.ledger.balance(REALIZED) and view.balance("NOPE") == 0
    with pytest.raises(AttributeError):
        view.balanced = False  # type: ignore[misc]


def test_reconcile_is_read_only_and_a_clean_exchange_is_unchanged(cfg):
    ex = history(cfg)
    assert ex.reconcile() == []
    corrupt(ex, 1, CASH, "credit", D("NaN"))
    before = (list(ex.ledger.entries), list(ex.fills), dict(ex.positions), list(ex.reporting_failures))
    ex.reconcile()
    assert (list(ex.ledger.entries), list(ex.fills), dict(ex.positions), list(ex.reporting_failures)) == before


def test_unexpected_errors_propagate(cfg, monkeypatch):
    ex = history(cfg)

    def boom():
        raise RuntimeError("bug")
    monkeypatch.setattr(ex.ledger, "is_balanced", boom)
    with pytest.raises(RuntimeError):
        ex.reconcile()

    def stop():
        raise KeyboardInterrupt
    monkeypatch.setattr(ex.ledger, "is_balanced", stop)
    with pytest.raises(KeyboardInterrupt):
        ex.reconcile()


def test_only_the_ledger_error_is_caught(cfg, monkeypatch):
    ex = history(cfg)

    def bad(*_):
        raise LedgerError("x")
    monkeypatch.setattr(ex.ledger, "balance", bad)
    assert ex.reconcile().count("ledger: invalid_amount") == 1
    assert exm  # module imported for the patch targets above
