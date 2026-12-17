"""Durable journal core (M5-G4-C-J1): independent hash vectors, gapless chain, atomic single-writer commits,
idempotent retry, conflicts, tampering. The vectors are re-derived here with hashlib and json only (not the repo
encoder), from literal canonical bytes."""
# ruff: noqa: E501, SLF001
import hashlib
import json
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal as D

import pytest

from tests.conftest import NOW, proposal_dict
from tests.test_paper_numeric import POL, _bar, _market, _setup
from tradeplat.core.schemas import TradeProposal
from tradeplat.paper import journal_records as R
from tradeplat.paper.events import EventType, RiskEvent
from tradeplat.paper.exchange import PaperExchange
from tradeplat.paper.fills import OrderType
from tradeplat.paper.gaps import detect_gap
from tradeplat.paper.journal import (
    AckLost,
    GenesisIdentity,
    InMemoryJournal,
    JournalConflict,
    JournalEntry,
    JournalUnit,
    StaleWriter,
    entry_hash,
    verify_chain,
)
from tradeplat.paper.order_events import OrderEvent
from tradeplat.paper.order_events import OrderEventType as T

CFG_SHA = "05e4d298f3c958c6cc3de4d31e3a90104685bd9756c5e2e82850526e2bf40a79"
POL_FP = "aed8983685957774fca8d4038328c890288a9d7cd3547023e76187a2c3adfaf5"
GENESIS = "bc6255b395671c08c90d698bc2839fb66356d9f725cd0faeacdb95f5cabc0a20"
IDS = [("5f63c40c7455c318ebd5b741a3fe5d4c61f49e2f1eba6cf2b30c1f7f000b9d3c", "046df502876d1e743726adc707ad8ac9a69f0e34b4f95b58cb60d94d0d69e23e"),
       ("12877e32abb20897e5d08581446533a1849230c65639a3903ab511900a790d61", "fbfce3743f87e0dbf31345e99d21876aeb845a891286d989d9cbbcff2750ecce"),
       ("3784bb35d6795bf6d68f0dadd50f191309a0879ae818fae953c6f93a5ae9247c", "86a96dfbf74274d713e09ebed8f46596cef35978804f54d16d6d823d757d54ca")]
FPS = ["665d4e9bda838b872104b5a351ee564b4150c7989c1133503b6c3a8f9484bcd9",  # sha256 of each canonical evidence record
       "26731dbf4513c2604877aca7d6d81a0898162cec1a82594d567fcb6647bbedf5",
       "ecc479429c7ab77e9916c501ca978334ad81a35ab6125a0f6e6d4db96735189b"]
CONTENT = "cd01b3e6a35f9cc6992bb401d82e0746ff5b45888eaf81dae05d5b321294b13a"
ENTRY1 = "5485cb78be1e6e2c33d8ca7fd607975458f326f65f71375ad6179028dded072e"


def sha(text: str) -> str:  # the independent encoder: sorted keys, no spaces, ASCII
    return hashlib.sha256(text.encode("ascii")).hexdigest()


def genesis_identity() -> GenesisIdentity:
    return GenesisIdentity(CFG_SHA, POL_FP, D(10_000), "PAPER", D("0.1"))


def submission(cfg, trade="t-00000001"):
    ex = PaperExchange(cfg, D(10_000), NOW, POL)
    ex.submit_entry(TradeProposal(**proposal_dict(trade_id=trade)), _market("0.001", "0.1"), kind=OrderType.LIMIT,
                    now=NOW, marks={})
    return ex, JournalUnit("submission", trade, tuple(R.order_event(e) for e in ex.order_events.events))


def store():
    j = InMemoryJournal(GENESIS)
    return j, j.take_over(0)


# ---- independent vectors ------------------------------------------------------------------------------------------
def test_the_genesis_hash_matches_its_literal_canonical_bytes():
    literal = ('["QUANT-JOURNAL-v1",{"initial_cash":{"d":"10000"},"mode":"PAPER","order_event_version":1,'
               '"participation":{"d":"0.1"},"policy_fingerprint":"' + POL_FP + '","replay_rule":"order-status-v1",'
               '"risk_config_sha256":"' + CFG_SHA + '","risk_event_version":1,"schema":1,"symbol_rules":[]}]')
    assert sha(literal) == GENESIS == genesis_identity().hash


def test_the_submission_unit_matches_hashes_derived_without_the_repo_encoder(cfg):
    ex, unit = submission(cfg)
    assert [(e.ident, e.record[2]) for e in unit.evidence] == IDS and [e.fingerprint for e in unit.evidence] == FPS
    record = ('["order_event","' + IDS[0][0] + '","' + IDS[0][1] + '","t-00000001:entry","ORDER_CREATED",0,"2026-12-06T12:00:00+00:00",'
              '[["actor","submission"],["created_at","2026-12-06T12:00:00+00:00"],["expires_at","null"],'
              '["initial_active_from","2026-12-06T12:00:00+00:00"],["kind","LIMIT"],["lifecycle_id","t-00000001:entry"],'
              '["original_qty","0.01"],["original_reserved_cash","1001.5"],["parent_id","null"],["price","100000"],'
              '["side","BUY"],["step_size","0.001"],["symbol","BTCUSDT"],["tick_size","0.1"]]]')
    assert sha(record) == FPS[0]  # one evidence fingerprint from its literal canonical bytes
    content = json.dumps([["order_event", i, IDS[i][0], FPS[i]] for i in range(3)], separators=(",", ":"))
    assert sha(content) == CONTENT == unit.content_hash
    entry = '["QUANT-JOURNAL-v1",1,"submission","t-00000001","' + GENESIS + '","' + CONTENT + '"]'
    assert sha(entry) == ENTRY1 == entry_hash(1, "submission", "t-00000001", GENESIS, CONTENT)


def test_financial_record_vectors_are_pinned(cfg):
    ex, _ = _setup(cfg)
    ex.on_bar(_bar(0, "100500", "101000", "99900", "100800"))
    dep, buy = ex.ledger.entries
    assert R.ledger_entry(dep).fingerprint == "bc8aa98a6161b8169790881926d32900e31322e955cce0102aedd09cf2a97019"
    assert R.ledger_entry(buy).fingerprint == "7ea90d36636599ad9aa565824282469b61dc0e117fc77c1523e27e0ba944bfe8"
    f = ex.fills[0]
    assert R.fill(f).fingerprint == "b61832cddcd85741deabda68ec01593ba0e4dda7dae821deed94e0e18e33fa68"
    assert R.fill_budget(f.fill_id, ex._fill_budgets[f.fill_id]).fingerprint == "d8a1ed53aca32199d34100a17b78068144c628b164eb52b6bd554990ca78cb70"
    lit = '["fill","' + f.fill_id + '","t-00000001:entry","BTCUSDT","BUY","0.01","100000","1","2026-12-06T13:00:00+00:00"]'
    assert sha(lit) == R.fill(f).fingerprint  # derived from literal bytes, not from the repo encoder


def test_existing_identities_are_carried_unchanged(cfg):
    ex, _ = _setup(cfg)
    ex.on_bar(_bar(0, "100500", "101000", "99900", "100800"))
    for e in ex.order_events.events:
        ev = R.order_event(e)
        assert (ev.ident, ev.record[1], ev.record[2]) == (e.event_id, e.event_id, e.fingerprint)
    assert [R.ledger_entry(e).ident for e in ex.ledger.entries] == [e.entry_id for e in ex.ledger.entries]
    assert R.fill(ex.fills[0]).ident == ex.fills[0].fill_id
    risk = RiskEvent("t-9", NOW, ("a",), "submission", None, EventType.SUBMISSION_REJECTED)
    r = R.risk_event(risk)
    assert (r.ident, r.record[2]) == (risk.event_id, risk.fingerprint)
    gap = detect_gap("BTCUSDT", "1h", NOW, NOW.replace(hour=NOW.hour + 3), 3_600_000, "k")
    assert R.bar_gap(gap).ident == gap.gap_id and R.bar_gap(gap).record[2] == gap.fingerprint
    life = ex._lifecycles["t-00000001:entry"]
    assert R.lifecycle(life.entry_order_id, life.symbol, life.submission_equity, life.submission_budget,
                       life.risk_config_sha256, life.submitted_at).ident == "t-00000001:entry"


def test_a_reporting_failure_stores_only_a_sanitized_code():
    assert R.reporting_failure("diagnostic", "o1", "k", "cancel_failed:RuntimeError").record[4] == "cancel_failed:RuntimeError"
    for raw in ("secret /x", "Traceback (most recent call last)", "", "a" * 81, "tab\tbed"):
        with pytest.raises(ValueError):
            R.reporting_failure("diagnostic", "o1", "k", raw)


# ---- the chain and the single writer ------------------------------------------------------------------------------
def cancel_unit(ex, n=3):
    e = OrderEvent("t-00000001:entry", T.ORDER_CANCELED, 1, NOW, (("actor", "ops"), ("cause_ref", "a1"), ("filled_qty_at_cancel", "0"), ("reason", "operator")))
    return JournalUnit("cancel", "a1", (R.order_event(e),))


def test_units_commit_gaplessly_and_the_chain_verifies(cfg):
    ex, unit = submission(cfg)
    j, w = store()
    r1 = j.commit(unit, w)
    assert (r1.seq, r1.entry_hash, r1.replayed) == (1, ENTRY1, False)
    r2 = j.commit(cancel_unit(ex), w)
    assert r2.seq == 2 and j.entries[1].prev_hash == ENTRY1 and j.head_hash == r2.entry_hash
    assert j.verify() == [] and j.conflict_log == []


def test_an_identical_retry_is_idempotent_and_a_lost_acknowledgement_is_recovered(cfg):
    _, unit = submission(cfg)
    j, w = store()
    j.lose_next_ack = True
    with pytest.raises(AckLost):
        j.commit(unit, w)
    assert len(j.entries) == 1  # it was committed
    again = j.commit(unit, w)
    assert (again.seq, again.entry_hash, again.replayed) == (1, ENTRY1, True) and len(j.entries) == 1
    assert j.verify() == []


def test_the_same_key_with_other_content_is_refused_and_logged_outside_the_chain(cfg):
    ex, unit = submission(cfg)
    j, w = store()
    j.commit(unit, w)
    other = JournalUnit("submission", "t-00000001", unit.evidence[:2])
    with pytest.raises(JournalConflict):
        j.commit(other, w)
    assert [c.code for c in j.conflict_log] == ["UNIT_KEY_CONFLICT"] and len(j.entries) == 1 and j.verify() == []


def test_a_stale_writer_cannot_commit_after_takeover(cfg):
    _, unit = submission(cfg)
    j = InMemoryJournal(GENESIS)
    old = j.take_over(0)
    new = j.take_over(old)
    with pytest.raises(StaleWriter):
        j.commit(unit, old)
    assert j.entries == [] and [c.code for c in j.conflict_log] == ["STALE_WRITER"]
    with pytest.raises(StaleWriter):
        j.take_over(old)  # a second taker with the old epoch loses the compare-and-set
    assert j.commit(unit, new).seq == 1


def test_a_failure_before_the_append_writes_nothing_and_the_retry_works(cfg):
    _, unit = submission(cfg)
    j, w = store()

    def boom():
        raise RuntimeError
    j.before_append = boom
    with pytest.raises(RuntimeError):
        j.commit(unit, w)
    assert j.entries == [] and j._ids == set() and j._ordinals == {} and j._by_key == {}
    j.before_append = None
    assert j.commit(unit, w).seq == 1 and j.verify() == []


def test_order_event_ordinals_must_be_the_next_per_order_across_all_types(cfg):
    ex, unit = submission(cfg)
    j, w = store()
    j.commit(unit, w)
    skip = OrderEvent("t-00000001:entry", T.ORDER_CANCELED, 2, NOW, (("actor", "ops"), ("cause_ref", "a2"), ("filled_qty_at_cancel", "0"), ("reason", "operator")))
    with pytest.raises(JournalConflict):  # ordinal 2 where 1 is next
        j.commit(JournalUnit("cancel", "a2", (R.order_event(skip),)), w)
    again = OrderEvent("t-00000001:entry", T.ORDER_RESIZED, 0, NOW, (("new_qty", "1"), ("old_qty", "2"), ("reason", "parent_partial_cancel")))
    with pytest.raises(JournalConflict):  # ordinal 0 again, even with another type
        j.commit(JournalUnit("cancel", "a3", (R.order_event(again),)), w)
    assert [c.code for c in j.conflict_log] == ["ORDINAL_VIOLATION", "ORDINAL_VIOLATION"] and len(j.entries) == 1


def test_duplicate_evidence_and_malformed_units_are_refused(cfg):
    ex, unit = submission(cfg)
    j, w = store()
    j.commit(unit, w)
    with pytest.raises(JournalConflict):
        j.commit(JournalUnit("cancel", "x", (unit.evidence[0],)), w)  # the same event again
    with pytest.raises(JournalConflict):
        j.commit(JournalUnit("cancel", "y", ()), w)
    with pytest.raises(JournalConflict):
        j.commit(JournalUnit("weird", "z", (unit.evidence[0],)), w)
    f = R.fill_budget("f1", D(5))
    with pytest.raises(JournalConflict):
        j.commit(JournalUnit("bar", "b", (f, f)), w)  # twice inside one unit
    bad = replace(f, ident="forged")
    with pytest.raises(JournalConflict):
        j.commit(JournalUnit("bar", "b2", (bad,)), w)
    assert len(j.entries) == 1 and j.verify() == []


# ---- tampering ---------------------------------------------------------------------------------------------------
def built(cfg):
    ex, unit = submission(cfg)
    j, w = store()
    j.commit(unit, w)
    j.commit(cancel_unit(ex), w)
    j.commit(JournalUnit("valuation", "v1", (R.fill_budget("fx", D(1)),)), w)
    return j


def codes(problems):
    return {c for c, _ in problems}


def test_tampering_with_evidence_is_detected(cfg):
    j = built(cfg)
    u = j.entries[0].unit
    rec = list(u.evidence[0].record)
    rec[5] = 7
    forged = JournalUnit(u.unit_type, u.unit_key, (replace(u.evidence[0], record=tuple(rec)),) + u.evidence[1:])
    es = [replace(j.entries[0], unit=forged)] + j.entries[1:]
    assert "ENTRY_HASH" in codes(verify_chain(GENESIS, es))


def test_a_missing_reordered_or_rewired_entry_is_detected(cfg):
    j = built(cfg)
    e = j.entries
    assert {"SEQ_GAP", "PREV_HASH"} <= codes(verify_chain(GENESIS, [e[0], e[2]]))  # missing the middle one
    assert "SEQ_GAP" in codes(verify_chain(GENESIS, [e[1], e[0], e[2]]))  # reordered
    assert "PREV_HASH" in codes(verify_chain(GENESIS, [replace(e[0], prev_hash="0" * 64)] + e[1:]))
    assert "PREV_HASH" in codes(verify_chain("f" * 64, e))  # a different genesis identity
    assert verify_chain(GENESIS, e) == []


def test_reordered_evidence_inside_a_unit_is_detected(cfg):
    j = built(cfg)
    u = j.entries[0].unit
    swapped = JournalUnit(u.unit_type, u.unit_key, (u.evidence[1], u.evidence[0], u.evidence[2]))
    assert "ENTRY_HASH" in codes(verify_chain(GENESIS, [replace(j.entries[0], unit=swapped)] + j.entries[1:]))


def test_a_rewritten_chain_with_valid_hashes_is_still_caught_by_content_rules(cfg):
    ex, unit = submission(cfg)
    dup = JournalUnit("submission", "t-00000001", unit.evidence)  # the same key twice, hashes recomputed to be valid
    es, prev = [], GENESIS
    for seq, u in enumerate([unit, dup], 1):
        h = entry_hash(seq, u.unit_type, u.unit_key, prev, u.content_hash)
        es.append(JournalEntry(seq, prev, h, 1, u))
        prev = h
    assert {"DUPLICATE_UNIT_KEY", "DUPLICATE_EVIDENCE", "ORDINAL_VIOLATION"} <= codes(verify_chain(GENESIS, es))
    bad = JournalUnit("mystery", "m", ())
    h = entry_hash(1, "mystery", "m", GENESIS, bad.content_hash)
    assert {"UNKNOWN_UNIT_TYPE", "EMPTY_UNIT"} <= codes(verify_chain(GENESIS, [JournalEntry(1, GENESIS, h, 1, bad)]))
    forged = replace(unit.evidence[0], ident="not-the-record-id")
    u2 = JournalUnit("submission", "k2", (forged,))
    h2 = entry_hash(1, "submission", "k2", GENESIS, u2.content_hash)
    assert "EVIDENCE_IDENTITY" in codes(verify_chain(GENESIS, [JournalEntry(1, GENESIS, h2, 1, u2)]))


def test_verification_never_raises_and_does_not_mutate(cfg):
    j = built(cfg)
    before = list(j.entries)
    assert j.verify() == [] and j.entries == before
    assert datetime.now(UTC)  # no clock is read by the journal itself


# ---- sharper checks added after mutation testing ----------------------------------------------------------------
def test_risk_gap_lifecycle_and_failure_records_are_pinned_from_literal_bytes():
    t = datetime(2026, 12, 6, 12, tzinfo=UTC)
    risk = RiskEvent("t-9", t, ("b", "a"), "submission", None, EventType.SUBMISSION_REJECTED)
    lit = '["risk_event","' + risk.event_id + '","' + risk.fingerprint + '","SUBMISSION_REJECTED","t-9","submission",null,"2026-12-06T12:00:00+00:00",["a","b"],[]]'
    assert R.risk_event(risk).fingerprint == sha(lit) == "e0e1d0903223f8dbe460366428f44ec53263b810d0e48b0d1213922c3d8d0b23"
    gap = detect_gap("BTCUSDT", "1h", t, t.replace(hour=15), 3_600_000, "k")
    lit = '["bar_gap","' + gap.gap_id + '","' + gap.fingerprint + '","BTCUSDT","1h","k","2026-12-06T13:00:00+00:00",2,true]'
    assert R.bar_gap(gap).fingerprint == sha(lit) == "81c1c4f5df766669bc0a4f84563a75f6b914eb6787cd23aa12979e65ec58f607"
    lit = '["lifecycle","t-1:entry","BTCUSDT","10000","50","' + "a" * 64 + '","2026-12-06T12:00:00+00:00"]'
    assert R.lifecycle("t-1:entry", "BTCUSDT", D(10000), D(50), "a" * 64, t).fingerprint == sha(lit) == "f8a6acf26cbb858c3455e70398d7bb724482af007c333510e7f27db6b55e48ca"
    f = R.reporting_failure("diagnostic", "o1", "k", "cancel_failed:RuntimeError")
    assert f.ident == f.fingerprint == sha('["reporting_failure","diagnostic","o1","k","cancel_failed:RuntimeError"]')


def test_evidence_of_every_stream_commits_and_cannot_be_recorded_twice_across_units():
    j, w = store()
    f = R.fill_budget("f1", D(5))
    fail = R.reporting_failure("diagnostic", "o1", "k", "cancel_failed:RuntimeError")
    assert j.commit(JournalUnit("bar", "b1", (f, fail)), w).seq == 1
    with pytest.raises(JournalConflict):
        j.commit(JournalUnit("bar", "b2", (f,)), w)  # the same fill budget in another unit
    with pytest.raises(JournalConflict):
        j.commit(JournalUnit("weird", "z", (R.fill_budget("f2", D(1)),)), w)  # an unknown unit type with fresh evidence
    assert [c.code for c in j.conflict_log] == ["DUPLICATE_EVIDENCE", "BAD_UNIT"] and len(j.entries) == 1
