"""Exact ledger arithmetic (M5-G4-B-B): integer units of 1e-18, no Decimal context involved, no rounding anywhere."""
from datetime import UTC, datetime
from decimal import ROUND_CEILING, ROUND_DOWN, ROUND_HALF_EVEN, ROUND_UP, Inexact, Rounded, localcontext
from decimal import Decimal as D
from functools import partial

import pytest

from tradeplat.paper.ledger import CAPITAL, CASH, FEES, REALIZED, Entry, Ledger, LedgerError, Line, _decimal, _units

T0 = datetime(2026, 1, 1, tzinfo=UTC)
BIG = D("99999999999999999999.999999999999999999")  # 20 integer and 18 fractional digits: the NUMERIC(38,18) limit
CONTEXTS = [(3, ROUND_UP), (28, ROUND_HALF_EVEN), (80, ROUND_DOWN), (5, ROUND_CEILING)]


def entry(eid, d, c=None, *, a="CASH", b="CAPITAL", at=T0):
    return Entry(eid, at, "", (Line(a, debit=d), Line(b, credit=d if c is None else c)))


@pytest.mark.parametrize(("prec", "rounding"), CONTEXTS)
def test_balances_are_exact_under_any_ambient_context(prec, rounding):
    lg = Ledger()
    lg.post(entry("a", BIG))
    lg.post(entry("b", D("0.000000000000000001")))
    total, minus_total = D("100000000000000000000"), D("-100000000000000000000")  # built outside the context
    with localcontext() as ctx:
        ctx.prec, ctx.rounding = prec, rounding
        ctx.traps[Inexact] = ctx.traps[Rounded] = True  # any rounding would raise
        assert lg.balance(CASH) == total
        assert lg.balance(CAPITAL) == minus_total
        assert lg.is_balanced()
        assert lg.realized_net_since(T0) == 0
        assert lg.post(entry("c", D("1.5"))) is True


def test_conversion_is_exact_and_context_free():
    for text in ("0", "-0", "0E-100", "1E+3", "123.456789", "-5.000000000000000001", "10000000000000000000"):
        x = D(text)
        with localcontext() as ctx:
            ctx.prec = 1
            assert _decimal(_units(x)) == x
    assert _units(D("123.456789")) == 123456789000000000000
    assert _units(D("0E-100")) == 0 and _units(D("-0")) == 0  # zero fits however it is written
    assert _decimal(5 * 10**18) == D(5) and str(_decimal(15 * 10**17)) == "1.5" and _decimal(-1) == D("-1E-18")


@pytest.mark.parametrize("bad", [D("NaN"), D("sNaN"), D("Infinity"), D("-Infinity"), 1, 1.5, True, "1", None,
                                 D("0.0000000000000000001"), D("100000000000000000000.1"), D("1E+21")])
def test_invalid_amounts_are_refused_with_fixed_text(bad):
    lg = Ledger()
    with pytest.raises(LedgerError) as err:
        lg.post(Entry("x", T0, "", (Line(CASH, debit=bad), Line(CAPITAL, credit=D(1)))))  # type: ignore[arg-type]
    assert str(err.value) == "invalid amount" and lg.entries == [] and lg._by_id == {}


def test_large_cancelling_totals_and_many_small_postings_are_exact():
    lg = Ledger()
    lg.post(Entry("big", T0, "", (Line(CASH, debit=BIG), Line(FEES, debit=BIG), Line(CAPITAL, credit=BIG),
                                  Line(REALIZED, credit=BIG))))
    lg.post(Entry("back", T0, "", (Line(CAPITAL, debit=BIG), Line(REALIZED, debit=BIG), Line(CASH, credit=BIG),
                                   Line(FEES, credit=BIG))))
    assert lg.balance(CASH) == 0 and lg.balance(FEES) == 0 and lg.is_balanced()
    small = D("0.000000000000000001")
    for i in range(1000):
        lg.post(entry(f"s{i}", small))
    with localcontext() as ctx:
        ctx.prec = 3
        assert lg.balance(CASH) == D("0.000000000000001")


def test_an_aggregate_beyond_the_column_range_is_still_exact():
    lg = Ledger()
    for i in range(3):
        lg.post(entry(f"e{i}", BIG))
    expected = D("299999999999999999999.999999999999999997")
    with localcontext() as ctx:
        ctx.prec = 3
        assert lg.balance(CASH) == expected  # no max_balance in the ledger: the exchange's policy owns that rule


def test_realized_totals_since_a_time_follow_the_sign_rules_under_any_context():
    lg = Ledger()
    day = datetime(2026, 1, 2, tzinfo=UTC)
    lg.post(Entry("old", T0, "", (Line(CASH, debit=D(9)), Line(REALIZED, credit=D(9)))))  # before `since`
    lg.post(Entry("win", day, "", (Line(CASH, debit=D("7.25")), Line(REALIZED, credit=D("7.25")))))
    lg.post(Entry("loss", day, "", (Line(REALIZED, debit=D("2.5")), Line(CASH, credit=D("2.5")))))
    lg.post(Entry("fee", day, "", (Line(FEES, debit=D("0.25")), Line(CASH, credit=D("0.25")))))
    for prec, rounding in CONTEXTS:
        with localcontext() as ctx:
            ctx.prec, ctx.rounding = prec, rounding
            assert lg.realized_net_since(day) == D("4.5") and lg.realized_net_since(T0) == D("13.5")


def test_unbalanced_and_malformed_entries_leave_the_ledger_unchanged():
    lg = Ledger()
    lg.post(entry("ok", D(5)))
    snapshot = (list(lg.entries), dict(lg._by_id))
    for bad in (entry("u", D(5), D("5.000000000000000001")), entry("z", D(0)),
                Entry("both", T0, "", (Line(CASH, debit=D(1), credit=D(1)), Line(CAPITAL, credit=D(0)))),
                Entry("neg", T0, "", (Line(CASH, debit=D(-1)), Line(CAPITAL, credit=D(-1))))):
        with pytest.raises(LedgerError):
            lg.post(bad)
        assert (list(lg.entries), dict(lg._by_id)) == snapshot


def test_a_one_unit_imbalance_is_seen_even_under_a_coarse_context():
    lg = Ledger()
    with localcontext() as ctx:
        ctx.prec = 3
        with pytest.raises(LedgerError, match="entry does not balance"):
            lg.post(entry("u", D("1000000"), D("1000000.000000000000000001")))


def test_identical_replay_is_a_no_op_and_conflicting_reuse_has_fixed_text():
    lg = Ledger()
    e = entry("SECRET-ID", D(5))
    assert lg.post(e) is True and lg.post(e) is False and len(lg.entries) == 1
    with pytest.raises(LedgerError) as err:
        lg.post(entry("SECRET-ID", D(6)))
    assert str(err.value) == "entry id reused with different content" and "SECRET" not in str(err.value)
    assert len(lg.entries) == 1


def test_a_line_tampered_after_posting_fails_closed_everywhere():
    for bad in (D("NaN"), 1.5, D("0.0000000000000000001")):
        lg = Ledger()
        lg.post(Entry("a", T0, "", (Line(CASH, debit=D(5)), Line(REALIZED, credit=D(5)))))
        object.__setattr__(lg.entries[0].lines[0], "debit", bad)  # CASH line: balance and is_balanced read it
        object.__setattr__(lg.entries[0].lines[1], "credit", bad)  # REALIZED line: realized_net_since reads it
        for call in (partial(lg.balance, CASH), lg.is_balanced, partial(lg.realized_net_since, T0)):
            with pytest.raises(LedgerError, match="invalid amount"):
                call()


def test_a_negative_line_is_refused_even_when_the_totals_balance():
    lg = Ledger()
    with pytest.raises(LedgerError, match="a line needs one non-negative side"):
        lg.post(Entry("neg", T0, "", (Line(CASH, debit=D(-1)), Line(FEES, debit=D(3)), Line(CAPITAL, credit=D(2)))))
    assert lg.entries == []


def test_is_balanced_sees_a_journal_that_no_longer_balances():
    lg = Ledger()
    lg.post(entry("a", D(5)))
    assert lg.is_balanced()
    object.__setattr__(lg.entries[0].lines[0], "debit", D(6))  # a valid amount, but the books no longer balance
    assert not lg.is_balanced()


def test_exact_decimals_come_back_without_a_trailing_exponent():
    assert str(_decimal(10 * 10**18)) == "10" and str(_decimal(25 * 10**17)) == "2.5" and str(_decimal(0)) == "0"
