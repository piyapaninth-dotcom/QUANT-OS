"""Audited operator resume and integrity clearance (M5-G4-C-J4)."""
# ruff: noqa: E501, SLF001
from decimal import Decimal as D

import pytest

from tests.test_paper_exchange_journal import BAR0, NOW, H, _bar, make, submit
from tests.test_paper_recovery import gen, rewrite
from tradeplat.paper import journal_records as R
from tradeplat.paper.exchange import OperatorError, ReportingFailure
from tradeplat.paper.journal import JournalConflict, JournalUnit
from tradeplat.paper.recovery import load_eligible, operator_allowlist, reconstruct, state_verified

OPS = frozenset({"alice"})
WHY = "reviewed the halt"


def halted(cfg):
    ex, j = make(cfg)
    submit(ex)
    ex.on_bar(_bar(0, *BAR0))
    ex.halt(now=NOW + H)
    return ex, j


def resume(ex, actor="alice", allowed=OPS, action="r1", basis=None, **kw):
    seq, fp, _ = basis or ex.authorization_basis(allowed)
    ex.resume_entries(actor=actor, allowed=allowed, action_id=action, at=NOW + 2 * H, reason=WHY, bound_seq=seq, state_fingerprint=fp, **kw)


def fail_integrity(ex, j):
    """An accounting-integrity failure on record, journaled (as the bar path does)."""
    rf = ReportingFailure("accounting_integrity", "t-1", "k", "x")
    ex.reporting_failures.append(rf)
    ex._commit_unit(JournalUnit("bar", "ibar", (R.reporting_failure(rf.kind, rf.subject_id, rf.bar_key, rf.message),)))
    return ex._failure_id(rf)


def test_the_allow_list_comes_from_the_environment_and_empty_means_nobody():
    assert operator_allowlist({"QUANT_OPERATOR_IDS": " alice, bob ,,"}) == {"alice", "bob"}
    assert operator_allowlist({}) == operator_allowlist({"QUANT_OPERATOR_IDS": " , "}) == frozenset()


def test_an_authorized_resume_is_committed_evidence_and_only_then_lifts_the_halt(cfg):
    ex, j = halted(cfg)
    n = len(j.entries)
    resume(ex)
    assert not ex.halted and len(j.entries) == n + 1
    unit = j.entries[-1].unit
    assert (unit.unit_type, unit.unit_key, unit.evidence[0].stream) == ("operator", "resume:r1", "operator_resume")
    assert unit.evidence[0].record[2] == "alice" and unit.evidence[0].record[4] == WHY
    r = reconstruct(j, gen(ex), OPS)
    assert not r.halted and r.operator_actions == ("resume:r1",) and state_verified(r, ex) == [] and load_eligible(j, gen(ex)) == []


def test_unauthorized_actors_and_an_empty_allow_list_are_refused_without_a_trace(cfg):
    ex, j = halted(cfg)
    n = len(j.entries)
    basis = ex.authorization_basis(OPS)
    for actor, allowed in (("mallory", OPS), ("alice", frozenset()), ("", OPS)):
        with pytest.raises(OperatorError, match="unauthorized"):
            resume(ex, actor=actor, allowed=allowed, basis=basis)
    assert ex.halted and len(j.entries) == n


def test_a_stale_or_forged_authorization_is_refused(cfg):
    ex, j = halted(cfg)
    seq, fp, _ = ex.authorization_basis(OPS)
    with pytest.raises(OperatorError, match="stale"):
        resume(ex, basis=(seq - 1, fp, []))
    with pytest.raises(OperatorError, match="stale"):
        resume(ex, basis=(seq, "0" * 64, []))
    ex.record_valuation({"BTCUSDT": D("100800")}, NOW + H, action_id="v1")  # the journal moved on
    with pytest.raises(OperatorError, match="stale"):
        resume(ex, basis=(seq, fp, []))
    assert ex.halted


def test_a_resume_needs_a_halt_a_verified_state_and_a_plain_reason(cfg):
    ex, j = make(cfg)
    with pytest.raises(OperatorError, match="not_halted"):
        resume(ex)
    ex.halt(now=NOW + H)
    seq, fp, _ = ex.authorization_basis(OPS)
    with pytest.raises(ValueError):
        ex.resume_entries(actor="alice", allowed=OPS, action_id="r2", at=NOW, reason="", bound_seq=seq, state_fingerprint=fp)
    ex._peak += 1  # live state drifted from the journal
    with pytest.raises(OperatorError, match="state_not_verified"):
        resume(ex, action="r3", basis=(seq, fp, []))
    assert ex.halted


def test_a_journal_failure_leaves_the_halt_in_place_and_the_retry_works(cfg):
    ex, j = halted(cfg)
    basis = ex.authorization_basis(OPS)
    j.before_append = lambda: (_ for _ in ()).throw(RuntimeError("down"))
    with pytest.raises(RuntimeError):
        resume(ex, basis=basis)
    j.before_append = None
    assert ex.halted
    resume(ex, basis=basis)
    assert not ex.halted


def test_repeating_the_same_resume_is_idempotent_and_a_conflicting_retry_is_refused(cfg):
    ex, j = halted(cfg)
    basis = ex.authorization_basis(OPS)
    resume(ex, basis=basis)
    n = len(j.entries)
    resume(ex, basis=basis)  # the identical retry (even though the head moved)
    assert len(j.entries) == n and not ex.halted
    with pytest.raises(JournalConflict):
        ex.resume_entries(actor="alice", allowed=OPS, action_id="r1", at=NOW + 2 * H, reason="another reason", bound_seq=basis[0], state_fingerprint=basis[1])
    assert len(j.entries) == n


def test_a_lost_acknowledgement_still_resumes_once(cfg):
    ex, j = halted(cfg)
    basis = ex.authorization_basis(OPS)
    n = len(j.entries)
    j.lose_next_ack = True
    resume(ex, basis=basis)
    assert not ex.halted and len(j.entries) == n + 1


def test_the_plain_resume_is_closed_for_a_journaled_exchange(cfg):
    ex, _ = halted(cfg)
    with pytest.raises(ValueError):
        ex.resume()
    assert ex.halted


# ---- integrity ----------------------------------------------------------------------------------------------------
def test_resume_is_refused_while_an_integrity_failure_is_unresolved_and_it_blocks_entries(cfg):
    ex, j = halted(cfg)
    fail_integrity(ex, j)
    assert ex.integrity_blocked and ex.entries_blocked
    with pytest.raises(OperatorError, match="integrity_block_unresolved"):
        resume(ex)
    assert ex.halted


def test_clearing_integrity_is_a_separate_audited_act_that_must_name_what_was_examined(cfg):
    ex, j = halted(cfg)
    fid = fail_integrity(ex, j)
    seq, fp, _ = ex.authorization_basis(OPS)
    kw = dict(actor="alice", allowed=OPS, at=NOW + 2 * H, reason="examined the ledger", bound_seq=seq, state_fingerprint=fp)
    with pytest.raises(OperatorError, match="examined_mismatch"):
        ex.clear_integrity(action_id="c1", examined=("wrong",), **kw)
    with pytest.raises(OperatorError, match="unauthorized"):
        ex.clear_integrity(action_id="c1", examined=(fid,), **{**kw, "actor": "mallory"})
    assert ex.integrity_blocked
    ex.clear_integrity(action_id="c1", examined=(fid,), **kw)
    assert not ex.integrity_blocked and ex.halted  # clearing does not resume
    assert j.entries[-1].unit.evidence[0].stream == "integrity_clearance"
    resume(ex, action="r9")
    assert not ex.halted


# ---- recovery reads the actions ---------------------------------------------------------------------------------------
def test_restart_reconstruction_understands_both_actions_and_never_resumes_on_its_own(cfg):
    ex, j = halted(cfg)
    r0 = reconstruct(j, gen(ex), OPS)
    assert r0.halted and r0.operator_actions == ()
    fid = fail_integrity(ex, j)
    assert reconstruct(j, gen(ex), OPS).integrity_failure
    seq, fp, _ = ex.authorization_basis(OPS)
    ex.clear_integrity(actor="alice", allowed=OPS, action_id="c1", at=NOW + 2 * H, reason="examined", bound_seq=seq, state_fingerprint=fp, examined=(fid,))
    r1 = reconstruct(j, gen(ex), OPS)
    assert r1.halted and not r1.integrity_failure and r1.operator_actions == ("integrity:c1",)
    resume(ex, action="r1")
    r2 = reconstruct(j, gen(ex), OPS)
    assert not r2.halted and r2.operator_actions == ("integrity:c1", "resume:r1") and state_verified(r2, ex) == []


def forged(j, ex, ev_list):
    f = rewrite(j, lambda i, ev: ev)
    for key, e in ev_list:
        f.commit(JournalUnit("operator", key, (e,)), f.epoch)
    return f


def fp_at(j, ex, **over):
    """The fingerprint of the state at the head of journal j, with some inputs altered."""
    from tradeplat.paper.recovery import state_fingerprint
    r = reconstruct(j, gen(ex), OPS)
    head = j.entries[-1].entry_hash
    args = dict(seq=len(j.entries), head_hash=head, accounts=r.accounts, qty={s: q for s, (q, _) in r.positions.items()},
                peak=r.peak, halted=r.halted, integrity_ids=r.integrity_ids) | over
    return state_fingerprint(**args)


def resume_ev(key, seq, fp, halt_seq=4, actor="alice"):
    return R.operator_resume(key, actor, NOW, WHY, seq, fp, halt_seq)


def test_a_forged_resume_is_honored_only_when_every_binding_matches(cfg):
    ex, j = halted(cfg)
    seq = len(j.entries)
    good = fp_at(j, ex)
    ok = reconstruct(forged(j, ex, [("resume:x", resume_ev("resume:x", seq, good))]), gen(ex), OPS)
    assert not ok.halted and ok.problems == []
    cases = {
        "actor": resume_ev("resume:x", seq, good, actor="mallory"),
        "sequence": resume_ev("resume:x", seq + 5, good),
        "fingerprint": resume_ev("resume:x", seq, "0" * 64),
        "fp_halted_flag": resume_ev("resume:x", seq, fp_at(j, ex, halted=False)),
        "fp_peak": resume_ev("resume:x", seq, fp_at(j, ex, peak=ex._peak + 1)),
        "halt_record": resume_ev("resume:x", seq, good, halt_seq=1),
    }
    for name, ev in cases.items():
        bad = reconstruct(forged(j, ex, [("resume:x", ev)]), gen(ex), OPS)
        assert bad.halted and any(p.startswith("operator:") for p in bad.problems), name
    # a resume when nothing is halted any more
    f = forged(j, ex, [("resume:x", resume_ev("resume:x", seq, good))])
    f.commit(JournalUnit("operator", "resume:y", (resume_ev("resume:y", seq + 1, fp_at(f, ex)),)), f.epoch)
    assert any(p.startswith("operator:resume_state") for p in reconstruct(f, gen(ex), OPS).problems)


def test_a_forged_resume_while_an_integrity_failure_is_live_and_forged_clearances_are_not_honored(cfg):
    ex, j = halted(cfg)
    fid = fail_integrity(ex, j)
    seq = len(j.entries)
    bad = forged(j, ex, [("resume:x", resume_ev("resume:x", seq, fp_at(j, ex)))])
    r = reconstruct(bad, gen(ex), OPS)
    assert r.halted and any(p.startswith("operator:resume_state") for p in r.problems)
    clear = lambda key, s_, fp, ids: R.integrity_clearance(key, "alice", NOW, WHY, s_, fp, ids)  # noqa: E731
    wrong = reconstruct(forged(j, ex, [("integrity:x", clear("integrity:x", seq, fp_at(j, ex), ("other",)))]), gen(ex), OPS)
    assert wrong.integrity_failure and any(p.startswith("operator:clearance_state") for p in wrong.problems)
    right = reconstruct(forged(j, ex, [("integrity:x", clear("integrity:x", seq, fp_at(j, ex), (fid,)))]), gen(ex), OPS)
    assert not right.integrity_failure and right.problems == []
    ex2, j2 = halted(cfg)  # nothing to clear
    none = reconstruct(forged(j2, ex2, [("integrity:x", clear("integrity:x", len(j2.entries), fp_at(j2, ex2), ()))]), gen(ex2), OPS)
    assert any(p.startswith("operator:clearance_state") for p in none.problems)


def test_clearing_needs_consistent_accounting_and_the_same_clearance_repeats_idempotently(cfg):
    ex, j = halted(cfg)
    fid = fail_integrity(ex, j)
    seq, fp, _ = ex.authorization_basis(OPS)
    kw = dict(actor="alice", allowed=OPS, at=NOW + 2 * H, reason="examined", bound_seq=seq, state_fingerprint=fp, examined=(fid,))
    ex.positions["BTCUSDT"].entry_fees += 1  # the fee attribution no longer matches the fills: reconcile sees it, the projection does not
    assert ex.authorization_basis(OPS)[2] == []
    with pytest.raises(OperatorError, match="accounting_not_consistent"):
        ex.clear_integrity(action_id="c2", **kw)
    ex.positions["BTCUSDT"].entry_fees -= 1
    ex.clear_integrity(action_id="c2", **kw)
    n = len(j.entries)
    ex.clear_integrity(action_id="c2", **kw)  # the head moved, but the identical retry is a no-op
    assert len(j.entries) == n
    with pytest.raises(JournalConflict):
        ex.clear_integrity(action_id="c2", **{**kw, "reason": "different"})


def test_a_naive_time_is_refused_for_both_actions(cfg):
    from datetime import datetime
    ex, j = halted(cfg)
    seq, fp, _ = ex.authorization_basis(OPS)
    with pytest.raises(ValueError):
        ex.resume_entries(actor="alice", allowed=OPS, action_id="n1", at=datetime(2026, 1, 1), reason=WHY, bound_seq=seq, state_fingerprint=fp)
    with pytest.raises(ValueError):
        ex.clear_integrity(actor="alice", allowed=OPS, action_id="n2", at=datetime(2026, 1, 1), reason=WHY, bound_seq=seq, state_fingerprint=fp, examined=())


def test_an_operator_action_needs_an_actor_a_plain_reason_and_a_real_sequence():
    for kw in (dict(actor=""), dict(reason="bad\nreason"), dict(reason=""), dict(bound_seq=0)):
        args = dict(actor="a", reason="ok", bound_seq=1) | kw
        with pytest.raises(ValueError):
            R.operator_resume("k", args["actor"], NOW, args["reason"], args["bound_seq"], "f" * 64, 1)
