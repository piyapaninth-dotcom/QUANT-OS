"""Structured journal evidence (M5-G3-B): schema, validation and the optional Entry.meta field."""
import hashlib
import json
from decimal import Decimal as D
from decimal import localcontext

import pytest

from tests.conftest import NOW
from tradeplat.paper.journal_meta import (
    JOURNAL_SCHEMA,
    JournalMetaError,
    deposit_meta,
    fill_meta,
    meta_fingerprint,
    validate_meta,
)
from tradeplat.paper.ledger import CAPITAL, CASH, Entry, Ledger, LedgerError, Line

FP = "a" * 64
FILL_ID = "t-00000001:entry:BTCUSDT:1h:2026-01-01T12:00:00+00:00"


def buy(**kw):
    base = dict(fill_id=FILL_ID, order_id="t-00000001:entry", lifecycle_id="t-00000001:entry", symbol="BTCUSDT",
                side="BUY", qty=D("0.01"), price=D("100000"), gross=D("1000"), fee=D("1"),
                bar_key="BTCUSDT:1h:2026-01-01T12:00:00+00:00", policy_fingerprint=FP)
    return fill_meta(**{**base, **kw})


def sell(**kw):
    return buy(side="SELL", removed_cost=D("1000"), allocated_entry_fee=D("1"), **kw)


def edit(meta, **changes):
    d = dict(meta)
    for k, v in changes.items():
        if v is None:
            d.pop(k, None)
        else:
            d[k] = v
    return tuple(sorted(d.items()))


def ok(meta, entry_id=FILL_ID):
    validate_meta(entry_id, meta)


def bad(meta, entry_id=FILL_ID):
    with pytest.raises(JournalMetaError) as err:
        validate_meta(entry_id, meta)
    return str(err.value)


LINES = (Line(CASH, debit=D(5)), Line(CAPITAL, credit=D(5)))


# ---- compatibility -----------------------------------------------------------------------------------------------
def test_existing_four_argument_entries_still_work_and_meta_defaults_to_empty():
    e = Entry("a", NOW, "memo", LINES)
    assert e.meta == () and Ledger().post(e)
    assert Entry("a", NOW, "memo", LINES) == e and Entry("a", NOW, "memo", LINES, ()) == e


def test_meta_takes_part_in_equality_and_the_entry_stays_frozen():
    a, b = Entry("a", NOW, "m", LINES), Entry("a", NOW, "m", LINES, deposit_meta(amount=D(5), policy_fingerprint=FP))
    assert a != b
    with pytest.raises(AttributeError):
        a.meta = ()  # type: ignore[misc]


# ---- builders and accepted forms ---------------------------------------------------------------------------------
def test_valid_deposit_buy_and_sell_evidence_is_accepted():
    dep = deposit_meta(amount=D("10000"), policy_fingerprint=FP)
    ok(dep, "deposit:initial")
    ok(buy())
    ok(sell())
    assert [n for n, _ in dep] == ["amount", "kind", "policy_fingerprint", "schema"]
    assert len(buy()) == 13 and len(sell()) == 15 and dict(buy())["schema"] == JOURNAL_SCHEMA == "journal/v1"
    assert dict(buy(qty=D("0.010")))["qty"] == "0.01"  # builders use the canonical decimal text


def test_builders_refuse_a_sell_without_its_cost_fields_and_a_buy_with_them():
    with pytest.raises(JournalMetaError):
        buy(side="SELL")
    with pytest.raises(JournalMetaError):
        buy(removed_cost=D(1), allocated_entry_fee=D(0))
    with pytest.raises(JournalMetaError):
        buy(side="SELL", removed_cost=D(1))


# ---- structure and key sets --------------------------------------------------------------------------------------
@pytest.mark.parametrize("meta", [
    [("kind", "deposit")], "x", (("a",),), (("a", "b", "c"),), (("a", 1),), ((1, "a"),), (["a", "b"],)])
def test_malformed_structure_is_refused(meta):
    bad(meta)


def test_keys_must_be_sorted_unique_and_exactly_the_schema_set():
    good = buy()
    bad(tuple(reversed(good)))  # not sorted
    bad(good + (good[-1],))  # duplicate name
    bad(good[:-1])  # a required key missing
    bad(edit(good, extra="1"))  # an extra key
    bad(edit(good, removed_cost="1"))  # a SELL key on a BUY
    for name in dict(sell()):
        bad(edit(sell(), **{name: None}))  # every single key is required for a SELL
    bad(edit(deposit_meta(amount=D(1), policy_fingerprint=FP), fill_id="x"), "deposit:initial")
    bad(())  # empty meta is only legal for a legacy entry, never as validated evidence


def test_schema_kind_and_side_must_be_known():
    bad(edit(buy(), schema="journal/v2"))
    bad(edit(buy(), schema=None))
    bad(edit(buy(), kind="refund"))
    bad(edit(buy(), side="HOLD"))
    bad(edit(buy(), side="buy"))


# ---- values ------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("text", ["1.0", "1E+1", "01", "NaN", "Infinity", "-Infinity", "-0", "-1", " 1", "1 ", "1_0",
                                  "", "+1", "1.", ".5", "0x1", "1e1", "123456789012345678901",  # 21 integer digits
                                  "0.0000000000000000001",  # 19 fraction digits
                                  "1" * 41, "1E+999999999"])
def test_numbers_must_be_canonical_finite_and_representable(text):
    for field in ("qty", "price", "gross", "fee"):
        bad(edit(buy(), **{field: text}))


def test_canonical_numbers_are_accepted_including_the_limits():
    for text in ("1", "0.00000001", "100000", "0.000000000000000001", "99999999999999999999.999999999999999999"):
        ok(edit(buy(), qty=text, price=text, gross=text))
    ok(edit(buy(), fee="0"))
    ok(edit(sell(), removed_cost="0", allocated_entry_fee="0"))


def test_signs_positive_amounts_nonnegative_fees():
    for field in ("qty", "price", "gross"):
        bad(edit(buy(), **{field: "0"}))
    bad(edit(deposit_meta(amount=D(1), policy_fingerprint=FP), amount="0"), "deposit:initial")
    for field in ("fee", "removed_cost", "allocated_entry_fee"):
        bad(edit(sell(), **{field: "-1"}))


def test_symbol_fingerprint_identifiers_and_fill_id():
    for sym in ("", "btcusdt", "BTC:USDT", "B" * 33, "BTC-USD"):
        bad(edit(buy(), symbol=sym))
    for fp in ("", "A" * 64, "a" * 63, "a" * 65, "g" * 64):
        bad(edit(buy(), policy_fingerprint=fp))
        bad(edit(deposit_meta(amount=D(1), policy_fingerprint=FP), policy_fingerprint=fp), "deposit:initial")
    for name in ("bar_key", "fill_id", "lifecycle_id", "order_id"):
        bad(edit(buy(), **{name: ""}), "" if name == "fill_id" else FILL_ID)
    assert "fill id" in bad(buy(), "some-other-entry")  # fill_id must equal the entry id


def test_messages_are_fixed_text_that_never_echo_the_value():
    secret = "SECRET-123"
    for meta in (edit(buy(), symbol=secret), edit(buy(), qty=secret), edit(buy(), policy_fingerprint=secret),
                 edit(buy(), side=secret), edit(buy(), schema=secret), edit(buy(), **{secret: "1"})):
        assert secret not in bad(meta)


# ---- ledger boundary ---------------------------------------------------------------------------------------------
def entry(meta, eid=FILL_ID):
    return Entry(eid, NOW, "m", LINES, meta)


def test_a_new_valid_entry_is_appended_once_and_an_identical_replay_is_a_noop():
    lg = Ledger()
    e = entry(buy())
    assert lg.post(e) is True and lg.post(entry(buy())) is False and lg.entries == [e]


def test_invalid_evidence_leaves_the_ledger_untouched_even_for_an_existing_id():
    lg = Ledger()
    good = entry(buy())
    lg.post(good)
    before = (list(lg.entries), dict(lg._by_id))
    with pytest.raises(JournalMetaError):  # new id
        lg.post(entry(edit(buy(fill_id="other"), qty="1.0"), "other"))
    with pytest.raises(JournalMetaError):  # an id that already exists: invalid input, not a conflict
        lg.post(entry(edit(buy(), qty="1.0")))
    assert (list(lg.entries), dict(lg._by_id)) == before


def test_valid_but_different_evidence_for_an_existing_id_is_a_conflict():
    lg = Ledger()
    lg.post(entry(buy()))
    with pytest.raises(LedgerError):
        lg.post(entry(buy(qty=D("0.02"))))
    with pytest.raises(LedgerError):
        lg.post(Entry(FILL_ID, NOW, "m", LINES))  # legacy form of the same id
    assert len(lg.entries) == 1


def test_legacy_entries_without_evidence_stay_legal():
    lg = Ledger()
    assert lg.post(Entry("legacy", NOW, "BUY 1 BTCUSDT @ 1", LINES)) and lg.is_balanced()


def test_evidence_is_removed_with_its_entry_the_way_the_exchange_rollback_does_it():
    lg = Ledger()
    lg.post(Entry("deposit:initial", NOW, "d", LINES, deposit_meta(amount=D(5), policy_fingerprint=FP)))
    n = len(lg.entries)
    lg.post(entry(buy()))
    for e in lg.entries[n:]:  # the same truncate-and-delete as PaperExchange._snapshot's undo
        del lg._by_id[e.entry_id]
    del lg.entries[n:]
    assert [e.entry_id for e in lg.entries] == ["deposit:initial"] and FILL_ID not in lg._by_id
    assert lg.post(entry(buy())) is True  # and a retry posts it once


# ---- fingerprint and context -------------------------------------------------------------------------------------
def test_meta_fingerprint_has_a_hand_hashed_vector():
    meta = deposit_meta(amount=D("10000"), policy_fingerprint=FP)
    payload = {"v": 1, "meta": [["amount", "10000"], ["kind", "deposit"], ["policy_fingerprint", FP],
                                ["schema", "journal/v1"]]}
    assert meta_fingerprint(meta) == hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    assert meta_fingerprint(buy()) != meta_fingerprint(buy(qty=D("0.02"))) != meta_fingerprint(sell())


def test_the_ambient_decimal_context_changes_nothing():
    expected = (buy(), meta_fingerprint(buy()))
    with localcontext() as ctx:
        ctx.prec, ctx.rounding = 3, "ROUND_UP"
        assert (buy(), meta_fingerprint(buy())) == expected
        ok(buy())
        ok(edit(buy(), qty="99999999999999999999.999999999999999999"))
        bad(edit(buy(), qty="1.0"))


def test_builders_produce_only_what_the_validator_accepts():
    for m, eid in ((deposit_meta(amount=D("0.5"), policy_fingerprint=FP), "deposit:initial"), (buy(), FILL_ID),
                   (sell(), FILL_ID)):
        ok(m, eid)
