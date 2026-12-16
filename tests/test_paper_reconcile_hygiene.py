"""reconcile() output hygiene (M5-G3-E-B): every message is a fixed catalog code, never an id, symbol, amount, lifecycle
id, bar key, exception text, path or SQL."""
import re
from dataclasses import replace
from decimal import Decimal as D

import pytest

import tradeplat.paper.exchange as mod
from tests.test_paper_lifecycle import _held
from tests.test_paper_numeric import _bar, _fee_scenario, _setup
from tests.test_paper_reconcile_journal import has
from tradeplat.paper.exchange import ReportingFailure

SECRET = "SECRETxK9"
SHAPE = re.compile(r"^[a-z]+: [a-z_]+(@\d+)?$")  # catalog form: area: lower_snake_code with an optional ordinal


def clean_form(problems):
    """Every message is catalog-shaped; none carries a digit run or a marker."""
    for p in problems:
        assert SHAPE.match(p), p
        assert SECRET not in p and not re.search(r"\d{2,}|Decimal|SELECT|[\\/]", p), p


def _sensitive(cfg):
    """A held position whose records carry planted markers and whose numbers are wrong everywhere."""
    ex, order = _held(cfg)
    ex.reporting_failures.append(ReportingFailure("diagnostic", SECRET + "order", SECRET + "bar", SECRET + "msg"))
    ex.reporting_failures.append(ReportingFailure(SECRET + "kind", SECRET, SECRET, "/etc/passwd SELECT * FROM x"))
    return ex, order


def test_reporting_failures_expose_only_the_category(cfg):
    ex, _ = _sensitive(cfg)
    p = ex.reconcile()
    assert "reporting: diagnostic" in p and "reporting: unknown_failure" in p and p.count("reporting: diagnostic") == 1
    clean_form(p)
    ex.reporting_failures.append(ReportingFailure("accounting_integrity", SECRET, SECRET, SECRET))
    assert "reporting: accounting_integrity" in ex.reconcile()


def test_every_value_bearing_branch_is_a_fixed_code_and_still_distinguishable(cfg):
    ex = _fee_scenario(cfg)[0]
    ex.fills[0] = replace(ex.fills[0], fee=ex.fills[0].fee + D("0.00000001"))  # fee off the policy
    ex.positions["BTCUSDT"].qty += D("0.5")
    ex.positions["BTCUSDT"].cost += 7
    ex.positions["BTCUSDT"].entry_fees += D("0.00000003")
    ex.positions["BTCUSDT"].lifecycle_id = SECRET
    ex.initial_cash += 3  # fills now replay to a different cash than the ledger holds
    p = ex.reconcile()
    clean_form(p)
    for code in ("fills: fee_policy_mismatch@0", "fills: cash_mismatch", "fills: fee_total_mismatch",
                 "positions: quantity_mismatch", "positions: cost_mismatch", "positions: fee_pool_mismatch",
                 "positions: lifecycle_mismatch", "ledger: asset_cost_mismatch"):
        assert code in p, code


def test_fill_lifecycle_and_budget_branches_carry_only_an_ordinal(cfg):
    ex = _fee_scenario(cfg)[0]
    ex.fills[0] = replace(ex.fills[0], fill_id=SECRET + "fill", order_id=SECRET + "order", symbol="BTCUSDT")
    p = ex.reconcile()
    clean_form(p)
    assert has(p, "fills: lifecycle_unknown@0") and has(p, "fills: budget_missing@0")


def test_a_flat_position_with_fee_residue_and_an_unknown_exit_lifecycle(cfg):
    ex = _fee_scenario(cfg)[0]
    ex.positions["BTCUSDT"].qty = D(0)
    ex.positions["BTCUSDT"].entry_fees = D("0.00000001")
    p = ex.reconcile()
    clean_form(p)
    assert "positions: flat_fee_residue" in p


def test_corrupted_fill_values_stay_fail_closed_with_fixed_text(cfg):
    ex, _ = _held(cfg)
    ex.fills[0] = replace(ex.fills[0], qty=D(0), symbol=SECRET)
    p = ex.reconcile()
    clean_form(p)
    assert "fills: invalid_fill_values" in p


def test_numeric_failure_and_foreign_exceptions_keep_their_behaviour(cfg, monkeypatch):
    ex, _ = _held(cfg)

    def numeric(self, problems):
        raise mod.NumericError(SECRET)
    monkeypatch.setattr(mod.PaperExchange, "_replay_fills", numeric)
    p = ex.reconcile()
    clean_form(p)
    assert "fills: replay_failed" in p

    for exc in (RuntimeError(SECRET), KeyboardInterrupt()):
        def boom(self, problems, exc=exc):
            raise exc
        monkeypatch.setattr(mod.PaperExchange, "_replay_fills", boom)
        with pytest.raises(type(exc)):
            ex.reconcile()


def test_a_clean_exchange_and_reconcile_stay_read_only(cfg):
    ex, _ = _held(cfg)
    before = (list(ex.fills), dict(ex.positions), ex.cash, len(ex.ledger.entries), list(ex.reporting_failures))
    assert ex.reconcile() == []
    assert (list(ex.fills), dict(ex.positions), ex.cash, len(ex.ledger.entries), list(ex.reporting_failures)) == before
    assert _setup(cfg)[0].reconcile() == []


def test_an_exit_of_an_unknown_lifecycle_the_fee_pool_and_the_budget_set_have_their_own_codes(cfg, monkeypatch):
    ex, order = _setup(cfg)
    ex.on_bar(_bar(0, "100500", "101000", "99900", "100800"))
    ex.on_bar(_bar(1, "90000", "90500", "88000", "89000"))  # the protective stop exits
    assert ex.fills[-1].side is mod.Side.SELL and ex.reconcile() == []
    del ex._lifecycles[order.order_id]
    p = ex.reconcile()
    clean_form(p)
    assert "fills: exit_lifecycle_unknown@1" in p and "fills: lifecycle_unknown@0" in p

    ex, _ = _held(cfg)
    ex._fill_budgets[SECRET] = D(1)  # a budget with no accepted entry fill behind it
    p = ex.reconcile()
    clean_form(p)
    assert p == ["fills: budget_set_mismatch"]

    from tradeplat.paper.numeric import NumericPolicy
    original = NumericPolicy.split_entry_fee

    def leaky(self, pool, qty_exited, qty_before):
        share, rest = original(self, pool, qty_exited, qty_before)
        return share, rest + D("0.00000001")  # attribution that no longer adds up to the pool
    monkeypatch.setattr(NumericPolicy, "split_entry_fee", leaky)
    p = _fee_scenario(cfg)[0].reconcile()
    clean_form(p)
    assert "fills: entry_fee_pool_mismatch" in p
