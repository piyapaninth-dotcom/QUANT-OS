import os
import subprocess
import sys
from datetime import UTC, datetime, timedelta, timezone
from decimal import ROUND_DOWN, localcontext

import pytest

from tests.conftest import proposal_dict
from tradeplat.core.schemas import TradeProposal
from tradeplat.paper.events import ContractError, EventType, RiskEvent, forget_after, proposal_fingerprint, record

T = datetime(2026, 1, 1, 12, tzinfo=UTC)


def _ev(kind=EventType.ENTRY_REFUSED_AT_FILL, trade="o1", at=T, v=("a", "b"), bar="B1", stage="execution"):
    return RiskEvent(trade, at, v, stage, bar, kind)


def test_fixed_vectors():  # literal hex: any change to identity or content rules must be deliberate
    e = _ev()
    assert e.event_id == "8a3336e23d248a5ede74c8bb0723f63f07f992217fd8e2d2f67f3b6800e79b3f"
    assert e.fingerprint == "4e5a144a797064a8e1bd09dc9d7816f926989980f6f3aff5642a50e60988b644"


def test_identity_ignores_time_and_violations_but_fingerprint_does_not():
    a, b = _ev(), _ev(at=T + timedelta(hours=1), v=("c",))
    assert a.event_id == b.event_id and a.fingerprint != b.fingerprint
    assert _ev(bar="B2").event_id != a.event_id and _ev(trade="o2").event_id != a.event_id
    assert _ev(v=("b", "a")).fingerprint == a.fingerprint  # violation order is canonical


def test_time_zone_does_not_change_the_fingerprint():
    local = T.astimezone(timezone(timedelta(hours=7)))
    assert _ev(at=local).fingerprint == _ev().fingerprint
    with pytest.raises(ContractError):
        _ev(at=datetime(2026, 1, 1))


def test_identity_per_type():
    stop = lambda bar: _ev(EventType.STOP_GAP_LOSS, "p", bar=bar)  # noqa: E731
    assert stop("B1").event_id == stop("B9").event_id  # one final event per lifecycle, whichever bar flattened it
    halt = lambda bar: _ev(EventType.HALT_ENTRY_CANCELLED, "o", bar=bar)  # noqa: E731
    assert halt(None).event_id == halt("B1").event_id  # cancelled once, wherever it happened
    nh = RiskEvent("x", T, ("numeric",), "execution", "B1", EventType.NUMERIC_HALT)
    assert nh.event_id == RiskEvent("y", T, (), "execution", "B1", EventType.NUMERIC_HALT).event_id
    with pytest.raises(ContractError):
        RiskEvent("x", T, (), "execution", None, EventType.NUMERIC_HALT)


def test_replay_is_noop_and_conflict_is_refused():
    log, idx = [], {}
    assert record(log, idx, _ev()) and not record(log, idx, _ev()) and len(log) == 1
    with pytest.raises(ContractError):
        record(log, idx, _ev(v=("different",)))
    assert len(log) == 1
    assert record(log, idx, _ev(bar="B2")) and len(log) == 2


def test_rollback_forgets_ids_so_a_retry_records_once():
    log, idx = [], {}
    record(log, idx, _ev(bar="B1"))
    record(log, idx, _ev(bar="B2"))
    forget_after(log, idx, 1)
    assert len(log) == 1 and len(idx) == 1
    assert record(log, idx, _ev(bar="B2")) and len(log) == 2


def test_hashes_do_not_depend_on_the_decimal_context_or_process():
    base = (_ev().event_id, _ev().fingerprint)
    with localcontext() as c:
        c.prec, c.rounding = 3, ROUND_DOWN
        assert (_ev().event_id, _ev().fingerprint) == base
    code = ("from tests.test_paper_events import _ev;e=_ev();print(e.event_id, e.fingerprint)")
    argv = [sys.executable, "-c", code]
    out = subprocess.run(argv, capture_output=True, text=True, check=True,  # noqa: S603 - fixed argv
                         env={**os.environ, "PYTHONHASHSEED": "123"}).stdout.split()
    assert tuple(out) == base


def test_conflict_changes_neither_list_nor_index_and_rollback_keeps_earlier_events():
    log, idx = [], {}
    for bar in ("B1", "B2", "B3"):
        record(log, idx, _ev(bar=bar))
    before = (list(log), dict(idx))
    with pytest.raises(ContractError):
        record(log, idx, _ev(bar="B2", v=("other",)))
    assert (log, idx) == before
    forget_after(log, idx, 2)
    assert [e.bar_key for e in log] == ["B1", "B2"]
    assert set(idx) == {e.event_id for e in log}  # B3's id gone, B1 and B2 kept


def _fp(**kw):
    return proposal_fingerprint(TradeProposal(**proposal_dict(**kw)))


def test_proposal_fingerprint_fixed_vector_and_equivalences():
    assert _fp() == "b0b18cac41b45bf4c965a3d4364042920c27fad2508abeab18b409c8b91f4830"
    assert _fp(proposed_position_size="0.010") == _fp(proposed_position_size="0.01")  # same number, same identity
    with localcontext() as c:
        c.prec, c.rounding = 3, ROUND_DOWN
        assert _fp() == "b0b18cac41b45bf4c965a3d4364042920c27fad2508abeab18b409c8b91f4830"


def test_proposal_fingerprint_sees_every_kind_of_change():
    base = _fp()
    for change in ({"proposed_position_size": "0.011"}, {"approval_status": "APPROVED"},
                   {"risk_validation_status": "APPROVED"}, {"news_context": "x"}, {"confidence_score": 0.5},
                   {"invalidation_conditions": ["z"]}):
        assert _fp(**change) != base, change


def test_proposal_fingerprint_same_instant_in_another_offset_is_the_same():
    d = proposal_dict()
    stamps = d["data_timestamps"]
    local = {k: v.astimezone(timezone(timedelta(hours=7))) for k, v in stamps.items()}
    assert proposal_fingerprint(TradeProposal(**{**d, "data_timestamps": local})) == _fp()


def test_evidence_changes_the_fingerprint_but_never_the_id_and_is_validated():
    plain = _ev(EventType.STOP_GAP_LOSS, "p", bar="B1")
    with_ev = RiskEvent("p", T, ("a", "b"), "execution", "B1", EventType.STOP_GAP_LOSS, (("loss", "10"), ("z", "1")))
    assert plain.event_id == with_ev.event_id and plain.fingerprint != with_ev.fingerprint
    assert with_ev.fingerprint == RiskEvent("p", T, ("b", "a"), "execution", "B1", EventType.STOP_GAP_LOSS,
                                            (("loss", "10"), ("z", "1"))).fingerprint
    assert with_ev.fingerprint != RiskEvent("p", T, ("a", "b"), "execution", "B1", EventType.STOP_GAP_LOSS,
                                            (("loss", "11"), ("z", "1"))).fingerprint
    for bad in ((("z", "1"), ("a", "2")), (("a", "1"), ("a", "2"))):  # unsorted, duplicate name
        with pytest.raises(ContractError):
            RiskEvent("p", T, (), "execution", "B1", EventType.STOP_GAP_LOSS, bad)
    log, idx = [], {}
    record(log, idx, with_ev)
    with pytest.raises(ContractError):  # same occurrence, different evidence = conflict
        record(log, idx, RiskEvent("p", T, ("a", "b"), "execution", "B1", EventType.STOP_GAP_LOSS, (("loss", "99"),)))
