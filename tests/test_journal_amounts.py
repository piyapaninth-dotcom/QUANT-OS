"""The independent journal replay validates every stored line amount before any arithmetic (M5-G4-B-C2-B)."""
from dataclasses import replace
from decimal import Decimal as D

import pytest

import tradeplat.paper.journal_replay as jr
from tests.test_journal_replay import codes, edit_line, history, mutate, run
from tradeplat.paper.journal_replay import replay_journal
from tradeplat.paper.ledger import CAPITAL, CASH, Line

BAD_AMOUNTS = [D("NaN"), D("sNaN"), D("Infinity"), D("-Infinity"), 1.5, 7, True, "1", None,
               D("0.0000000000000000001"), D("1" * 21), D("-1")]


def with_line(entry, account, **kw):
    return edit_line(entry, account, **kw)


@pytest.mark.parametrize("bad", BAD_AMOUNTS, ids=repr)
@pytest.mark.parametrize("side", ["debit", "credit"])
def test_an_invalid_stored_amount_is_a_fixed_finding_and_never_raises(cfg, bad, side):
    ex = history(cfg)
    es = list(ex.ledger.entries)
    # entry 1 is the BUY fill: break its CASH line (a credit line) or its asset line (a debit line)
    account = "CASH" if side == "credit" else "ASSET:BTCUSDT"
    s = run(ex, cfg, mutate(es, 1, lines=with_line(es[1], account, **{side: bad}).lines))
    assert "amount_invalid" in codes(s) and "replay_incomplete" in codes(s) and not s.verified
    assert s.tainted_symbols == ("BTCUSDT",)
    assert "BTCUSDT" not in str(s.problems) and "NaN" not in str(s.problems)  # fixed codes only
    assert all(p.qty == 0 for p in s.positions)  # the corrupt entry and its dependants were not applied


def test_a_two_sided_line_and_a_cancelling_pair_of_bad_lines_are_both_findings(cfg):
    ex = history(cfg)
    es = list(ex.ledger.entries)
    two_sided = mutate(es, 1, lines=with_line(es[1], "CASH", debit=D(5)).lines)  # debit and credit on one line
    assert "amount_invalid" in codes(run(ex, cfg, two_sided))
    # +5 and -5 cancel in a sum, yet each line is malformed and must be reported
    cancelling = (Line("CASH", debit=D(5)), Line("CAPITAL", debit=D(-5)), *es[1].lines)
    assert "amount_invalid" in codes(run(ex, cfg, mutate(es, 1, lines=cancelling)))


def test_an_invalid_account_type_is_a_finding(cfg):
    ex = history(cfg)
    es = list(ex.ledger.entries)
    for account in (None, 5, b"CASH"):
        lines = (replace(es[1].lines[0], account=account), *es[1].lines[1:])
        assert "amount_invalid" in codes(run(ex, cfg, mutate(es, 1, lines=lines)))
    assert "amount_invalid" in codes(run(ex, cfg, mutate(es, 1, lines=(es[1].lines[0], "not a line"))))


def test_an_invalid_amount_in_the_deposit_taints_everything(cfg):
    ex = history(cfg)
    es = list(ex.ledger.entries)
    s = run(ex, cfg, mutate(es, 0, lines=(Line(CASH, debit=D("NaN")), Line(CAPITAL, credit=D(10000)))))
    assert "amount_invalid@0" in s.problems and not s.verified
    assert all(p.qty == 0 for p in s.positions) and "entry_before_deposit" in codes(s)


def test_corruption_followed_by_later_entries_taints_them_but_replay_continues(cfg):
    ex = history(cfg)
    es = list(ex.ledger.entries)
    s = run(ex, cfg, mutate(es, 1, lines=with_line(es[1], "CASH", credit=D("NaN")).lines))
    assert s.problems[0] == "amount_invalid@1" and "tainted_input@2" in s.problems and s.entries_checked == len(es)


def test_unexpected_programming_errors_still_propagate(cfg, monkeypatch):
    ex = history(cfg)

    def boom(x):
        raise RuntimeError("programming error")
    monkeypatch.setattr(jr, "to_units", boom)
    with pytest.raises(RuntimeError):
        run(ex, cfg)

    def interrupt(x):
        raise KeyboardInterrupt
    monkeypatch.setattr(jr, "to_units", interrupt)
    with pytest.raises(KeyboardInterrupt):
        run(ex, cfg)


def test_the_replay_stays_read_only_and_clean_histories_are_unchanged(cfg):
    ex = history(cfg)
    es = list(ex.ledger.entries)
    before = [(e.entry_id, e.lines, e.meta) for e in es]
    assert replay_journal(es, ex.policy, cfg.taker_fee_rate).verified
    s = run(ex, cfg, mutate(es, 1, lines=with_line(es[1], "CASH", credit=D("NaN")).lines))
    assert not s.verified and [(e.entry_id, e.lines, e.meta) for e in es] == before
