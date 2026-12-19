"""Independent journal replay (M5-G3-D-B): clean histories verify; every corruption gets its fixed code."""
from dataclasses import replace
from decimal import Decimal as D
from decimal import localcontext

import pytest

import tradeplat.paper.journal_replay as jr
from tests.conftest import NOW, proposal_dict
from tests.test_paper_lifecycle import _held
from tests.test_paper_numeric import POL, _bar, _market, _setup
from tests.test_paper_regression import ENTRY_BAR, STOP_GAP
from tradeplat.core.schemas import TradeProposal
from tradeplat.paper.fills import OrderType
from tradeplat.paper.journal_replay import replay_journal
from tradeplat.paper.ledger import CASH, Line


def run(ex, cfg, entries=None, policy=POL):
    return replay_journal(list(ex.ledger.entries if entries is None else entries), policy, cfg.taker_fee_rate)


def codes(state):
    return [p.split("@")[0] for p in state.problems]


def mutate(entries, i, **kw):
    out = list(entries)
    out[i] = replace(out[i], **kw)
    return out


def edit_meta(entry, **changes):
    d = dict(entry.meta)
    d.update(changes)
    return replace(entry, meta=tuple(sorted(d.items())))


def edit_line(entry, account, **kw):
    return replace(entry, lines=tuple(replace(x, **kw) if x.account == account else x for x in entry.lines))


def history(cfg):
    ex, _ = _held(cfg)
    ex.on_bar(_bar(1, *STOP_GAP))
    return ex


# ---- clean histories ----------------------------------------------------------------------------------------------
def test_empty_journal_has_no_deposit(cfg):
    s = replay_journal([], POL, cfg.taker_fee_rate)
    assert not s.verified and codes(s) == ["deposit_missing", "replay_incomplete"]


def test_deposit_only_and_open_position_verify_and_match_the_exchange(cfg):
    ex, _ = _setup(cfg)
    s = run(ex, cfg)
    assert s.verified and s.cash == D(10_000) and s.positions == () and s.problems == ()
    ex, _ = _held(cfg)
    s = run(ex, cfg)
    pos = ex.positions["BTCUSDT"]
    [ps] = s.positions
    assert s.verified and s.cash == ex.cash and (ps.qty, ps.cost, ps.entry_fee_pool, ps.lifecycle_id) == (
        pos.qty, pos.cost, pos.entry_fees, pos.lifecycle_id)


def test_closed_lifecycle_matches_ledger_balances(cfg):
    ex = history(cfg)
    s = run(ex, cfg)
    [ps] = s.positions
    assert s.verified and ps.qty == 0 and ps.cost == 0 and ps.entry_fee_pool == 0 and ps.lifecycle_id == ""
    assert s.cash == ex.cash and s.total_fees == ex.ledger.balance("FEES")
    assert s.realized_pnl == -ex.ledger.balance("REALIZED_PNL") and s.entries_checked == len(ex.ledger.entries)
    assert s.allocated_entry_fees == D(str(sum(D(dict(e.meta)["fee"]) for e in ex.ledger.entries[1:]
                                               if dict(e.meta)["side"] == "BUY")))


def test_partial_entries_partial_exit_and_two_lifecycles(cfg):
    ex, _ = _setup(cfg)
    ex.on_bar(_bar(0, *ENTRY_BAR[:4], v="0.04"))
    ex.on_bar(_bar(1, *ENTRY_BAR))  # rest of the entry
    ex.on_bar(_bar(2, "103500", "104000", "103200", "103800", v="0.03"))  # take-profit sells part
    ex.on_bar(_bar(3, *STOP_GAP))  # the stop flattens the rest
    ex.submit_entry(TradeProposal(**proposal_dict(trade_id="t-00000002")), _market("0.001", "0.1"),
                    kind=OrderType.LIMIT, now=NOW, marks={})
    ex.on_bar(_bar(4, "100000", "100100", "99950", "100050"))
    s = run(ex, cfg)
    assert len([e for e in ex.ledger.entries if dict(e.meta).get("kind") == "fill"]) >= 5
    assert s.verified and s.cash == ex.cash and ex.reconcile() == []
    [ps] = s.positions
    assert ps.lifecycle_id == "t-00000002:entry"


def test_manual_close_verifies(cfg):
    ex, _ = _held(cfg)
    ex.close_position("BTCUSDT", _bar(1, *ENTRY_BAR).open_time, action_id=str(_bar(1, *ENTRY_BAR).open_time), actor="t")
    ex.on_bar(_bar(1, *ENTRY_BAR))
    assert run(ex, cfg).verified


# ---- corruption: each gets its code and an unverified result ------------------------------------------------------
def bad(state, code):
    assert not state.verified and code in codes(state) and codes(state)[-1] == "replay_incomplete"


def test_duplicate_and_conflicting_ids_are_never_applied_twice(cfg):
    ex = history(cfg)
    es = list(ex.ledger.entries)
    s = run(ex, cfg, es + [es[1]])
    bad(s, "duplicate_entry_id")
    assert s.cash == run(ex, cfg).cash  # the duplicate changed nothing
    s = run(ex, cfg, es + [replace(es[1], memo="other")])
    bad(s, "conflicting_entry_id")


def test_missing_provenance_unknown_schema_and_invalid_meta(cfg):
    ex = history(cfg)
    es = list(ex.ledger.entries)
    bad(run(ex, cfg, mutate(es, 1, meta=())), "missing_provenance")
    bad(run(ex, cfg, mutate(es, 1, meta=edit_meta(es[1], schema="journal/v9").meta)), "unknown_schema")
    bad(run(ex, cfg, mutate(es, 1, meta=edit_meta(es[1], qty="1.0").meta)), "meta_invalid")


def test_unbalanced_entry_and_policy_mismatch(cfg):
    ex = history(cfg)
    es = list(ex.ledger.entries)
    bad(run(ex, cfg, mutate(es, 1, lines=es[1].lines[:-1])), "unbalanced_entry")
    bad(run(ex, cfg, mutate(es, 1, meta=edit_meta(es[1], policy_fingerprint="b" * 64).meta)), "policy_mismatch")


@pytest.mark.parametrize("account,kw,code", [
    (CASH, dict(debit=D(0), credit=D("5")), "cash_wrong"),
    ("FEES", dict(debit=D("0.01")), "fee_line_wrong"),
    ("ASSET:BTCUSDT", dict(debit=D("1")), "asset_line_wrong")])
def test_wrong_posting_lines_are_named_and_unverified(cfg, account, kw, code):
    ex = history(cfg)
    es = list(ex.ledger.entries)
    e = es[1]
    lines = tuple(replace(x, **kw) if x.account == account else x for x in e.lines)
    # keep the entry balanced so the wrong amount, not imbalance, is what is found
    diff = sum(x.debit - x.credit for x in lines)
    lines += (Line("CAPITAL", credit=diff if diff > 0 else D(0), debit=-diff if diff < 0 else D(0)),)
    s = run(ex, cfg, mutate(es, 1, lines=lines))
    bad(s, code)


def test_wrong_pnl_line_and_wrong_evidence_amounts(cfg):
    ex = history(cfg)
    es = list(ex.ledger.entries)
    sell = len(es) - 1
    assert dict(es[sell].meta)["side"] == "SELL"
    bad(run(ex, cfg, mutate(es, sell, lines=tuple(x for x in es[sell].lines if x.account != "REALIZED_PNL"))),
        "unbalanced_entry")
    for field, code in (("gross", "gross_wrong"), ("fee", "fee_wrong"), ("removed_cost", "cost_removed_wrong"),
                        ("allocated_entry_fee", "allocated_fee_wrong")):
        s = run(ex, cfg, mutate(es, sell, meta=edit_meta(es[sell], **{field: "7"}).meta))
        bad(s, code)


def test_wrong_lifecycle_oversell_and_missing_or_misplaced_deposit(cfg):
    ex = history(cfg)
    es = list(ex.ledger.entries)
    bad(run(ex, cfg, mutate(es, 2, meta=edit_meta(es[2], lifecycle_id="other").meta)), "lifecycle_wrong")
    bad(run(ex, cfg, mutate(es, 2, meta=edit_meta(es[2], qty="999", gross="1").meta)), "oversell")
    s = run(ex, cfg, es[1:])
    bad(s, "entry_before_deposit")
    assert "deposit_missing" in codes(s)
    bad(run(ex, cfg, es + [es[0]]), "duplicate_entry_id")
    other = replace(es[0], entry_id="deposit:second")
    other = replace(other, meta=edit_meta(es[0], kind="deposit").meta)
    bad(run(ex, cfg, es[:2] + [other]), "deposit_misplaced")


def test_reordered_history_is_detected(cfg):
    ex = history(cfg)
    es = list(ex.ledger.entries)
    assert not run(ex, cfg, [es[0], es[2], es[1]]).verified


def test_corruption_taints_later_entries_of_that_symbol(cfg):
    ex = history(cfg)
    es = list(ex.ledger.entries)
    s = run(ex, cfg, mutate(es, 1, meta=edit_meta(es[1], lifecycle_id="other").meta))
    assert s.tainted_symbols == ("BTCUSDT",) and "tainted_input" in codes(s) and not s.verified
    assert all(p.qty == 0 for p in s.positions)  # nothing from the corrupt entry or its dependants was applied


def test_a_deposit_with_wrong_lines_is_reported(cfg):
    ex = history(cfg)
    es = list(ex.ledger.entries)
    s = run(ex, cfg, mutate(es, 0, lines=(Line(CASH, debit=D(1)), Line("CAPITAL", credit=D(1)))))
    bad(s, "deposit_lines_wrong")


# ---- hygiene ---------------------------------------------------------------------------------------------------
def test_problems_are_fixed_codes_without_ids_memo_or_values(cfg):
    ex = history(cfg)
    es = list(ex.ledger.entries)
    secret = "SECRET-ID-123"
    es = [replace(e, memo=secret) for e in es]
    es = es + [replace(es[1], entry_id=es[1].entry_id)]
    s = run(ex, cfg, mutate(es, 2, meta=edit_meta(es[2], symbol="BTCUSDT", lifecycle_id=secret).meta))
    text = " ".join(s.problems)
    assert secret not in text and es[1].entry_id not in text and "Decimal" not in text
    assert all(p.split("@")[0].replace("_", "").isalpha() and (("@" not in p) or p.split("@")[1].isdigit())
               for p in s.problems)


def test_replay_needs_only_entries_and_does_not_mutate_them(cfg):
    ex = history(cfg)
    es = tuple(ex.ledger.entries)
    before = list(es)
    run(ex, cfg, es)
    assert list(es) == before and list(ex.ledger.entries) == before


def test_decimal_context_does_not_change_the_result(cfg):
    ex = history(cfg)
    want = run(ex, cfg)
    with localcontext() as ctx:
        ctx.prec, ctx.rounding = 3, "ROUND_UP"
        assert run(ex, cfg) == want


def test_unexpected_programming_errors_propagate(cfg, monkeypatch):
    ex = history(cfg)

    def boom(*a, **k):
        raise RuntimeError("programming error")
    monkeypatch.setattr(type(POL), "removed_cost", boom)
    with pytest.raises(RuntimeError):
        run(ex, cfg)


def test_numeric_policy_failures_become_a_fixed_code(cfg):
    ex = history(cfg)
    tight = replace(POL, max_notional=D("100"))
    s = replay_journal(ex.ledger.entries, tight, cfg.taker_fee_rate)
    assert "policy_mismatch" in codes(s) or "numeric_invalid" in codes(s)


def test_rollback_and_retry_leave_the_journal_verifiable(cfg, monkeypatch):
    import tradeplat.paper.exchange as mod
    ex, _ = _setup(cfg)
    real = mod.Fill
    monkeypatch.setattr(mod, "Fill", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("x")))
    with pytest.raises(RuntimeError):
        ex.on_bar(_bar(0, *ENTRY_BAR))
    monkeypatch.setattr(mod, "Fill", real)
    assert run(ex, cfg).verified
    ex.on_bar(_bar(0, *ENTRY_BAR))
    assert run(ex, cfg).verified and jr.replay_journal is replay_journal


def test_a_wrong_pnl_line_with_a_balancing_offset_is_named(cfg):
    ex = history(cfg)
    es = list(ex.ledger.entries)
    e = es[-1]
    assert any(x.account == "REALIZED_PNL" for x in e.lines)
    lines = tuple(replace(x, debit=x.debit + D(3)) if x.account == "REALIZED_PNL" else x for x in e.lines)
    lines += (Line("CAPITAL", credit=D(3)),)
    bad(run(ex, cfg, mutate(es, len(es) - 1, lines=lines)), "pnl_wrong")


def test_split_or_extra_lines_are_named(cfg):
    ex = history(cfg)
    es = list(ex.ledger.entries)
    e = es[1]
    cash = next(x for x in e.lines if x.account == "CASH")
    half = cash.credit / 2
    rest = tuple(x for x in e.lines if x.account != "CASH")
    split = rest + (Line("CASH", credit=half), Line("CASH", credit=cash.credit - half))
    bad(run(ex, cfg, mutate(es, 1, lines=split)), "line_extra")
    bad(run(ex, cfg, mutate(es, 1, lines=e.lines + (Line("MISC"),))), "line_extra")
