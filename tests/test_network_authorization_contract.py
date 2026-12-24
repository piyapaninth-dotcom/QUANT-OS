"""Pure foundation of the authorization repository (M2-C8e-2): offline, no database, no network."""
import ast
import dataclasses
import hashlib
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest

from tradeplat.market_data import network_authorization_contract as c
from tradeplat.market_data import network_capabilities as nc
from tradeplat.market_data.network_capabilities import Capability, DeploymentIdentity

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "tradeplat" / "market_data" / "network_authorization_contract.py"
NOW = datetime(2030, 1, 1, 12, 0, tzinfo=UTC)
D1 = "123e4567-e89b-42d3-a456-426614174000"
D2 = "123e4567-e89b-42d3-a456-426614174001"
CAP = Capability.BINANCE_REST_PUBLIC


def policy(cap: Capability = CAP, **over: object) -> nc.CapabilityPolicy:
    base: dict[str, object] = dict(
        schema_version=1, capability=cap, provider=nc.PROVIDER_OF[cap], protocol=nc.PROTOCOL_OF[cap],
        hosts=("a.example.test",), endpoints=("/v1/one",), budget_per_min=10, request_timeout_ms=2000,
        connect_timeout_ms=1000, max_body_bytes=5000, max_lifetime_s=3600)
    base.update(over)
    return nc.CapabilityPolicy(**base)  # type: ignore[arg-type]


def snap(p: nc.CapabilityPolicy | None = None, **over: object) -> c.StoredSnapshot:
    p = p or policy()
    raw = nc.policy_to_canonical(p)
    base: dict[str, object] = dict(policy_hash=nc.policy_hash(p), capability=p.capability.value,
                                   canonical_policy=raw, max_lifetime_s=p.max_lifetime_s)
    base.update(over)
    return c.StoredSnapshot(**base)  # type: ignore[arg-type]


def dep(gen: int = 1, dep_id: str = D1, **over: object) -> c.StoredDeployment:
    base: dict[str, object] = dict(generation=gen, deployment_id=dep_id, operator="alice", reason="first",
                                   created_at=NOW)
    base.update(over)
    return c.StoredDeployment(**base)  # type: ignore[arg-type]


def auth(epoch: int = 1, **over: object) -> c.StoredAuthorization:
    base: dict[str, object] = dict(
        capability=CAP.value, epoch=epoch, policy_hash=nc.policy_hash(policy()), deployment_id=D1,
        not_before=NOW - timedelta(minutes=1), expires_at=NOW + timedelta(minutes=59), lifetime_s=3600,
        operator="alice", reason="go", created_at=NOW)
    base.update(over)
    return c.StoredAuthorization(**base)  # type: ignore[arg-type]


def revocation(epoch: int = 1, **over: object) -> c.StoredRevocation:
    base: dict[str, object] = dict(capability=CAP.value, epoch=epoch, operator="bob", reason="stop", created_at=NOW)
    base.update(over)
    return c.StoredRevocation(**base)  # type: ignore[arg-type]


def critical(**over: object) -> c.CriticalFacts:
    base: dict[str, object] = dict(capability=CAP, now=NOW, snapshot=snap(), deployments=(dep(),),
                                   authorization=auth(), revocation=None, restricted=False)
    base.update(over)
    return c.CriticalFacts(**base)  # type: ignore[arg-type]


def verify(**over: object) -> c.VerifiedFacts:
    return c.verify_permission_critical(critical(**over), expected=DeploymentIdentity(D1),
                                        compiled_hash=nc.policy_hash(policy()))


ACTIVATE = c.ActivationRef(CAP, 1, nc.policy_hash(policy()), D1, 3600, "alice", "go")
REVOKE = c.RevocationRef(CAP, 1, "bob", "stop")
PROVISION = c.DeploymentRef(c.OperationKind.DEPLOYMENT_PROVISION, D1, "alice", "first")
REGISTER = c.PolicyRegisterRef.of(nc.policy_to_canonical(policy()))


# ---------- capability to provider-state mapping ----------

def test_the_three_capabilities_map_to_independent_state_rows():
    assert dict(c.CAPABILITY_STATE_KEY) == {
        Capability.BINANCE_REST_PUBLIC: "binance_spot", Capability.COINGECKO_REST_METADATA: "coingecko_rest_metadata",
        Capability.BINANCE_WS_NOTIFY: "binance_ws_notify"}
    assert len(set(c.CAPABILITY_STATE_KEY.values())) == 3 and set(c.CAPABILITY_STATE_KEY) == set(Capability)
    assert c.state_key("binance_ws_notify") == "binance_ws_notify" and c.state_key(CAP) == "binance_spot"


def test_the_mapping_cannot_be_changed_and_refuses_unknown_names():
    with pytest.raises(TypeError):
        c.CAPABILITY_STATE_KEY[CAP] = "other"  # type: ignore[index]
    for bad in ("BINANCE_REST_PUBLIC", " binance_rest_public", "binance", "binance_spot", "", None, 1, "*"):
        with pytest.raises(nc.ContractError):
            c.state_key(bad)


def test_the_legacy_provider_allowlist_is_untouched():
    from tradeplat.market_data.provider_state import ALLOWED_PROVIDERS
    assert ALLOWED_PROVIDERS == frozenset({"binance_spot"})


# ---------- operation references ----------

def test_every_reference_type_is_immutable_and_keyed_by_what_the_database_enforces():
    keys = {REGISTER: ("policy", REGISTER.policy_hash), PROVISION: ("deployment", D1),
            ACTIVATE: ("authorization", CAP.value, "1"), REVOKE: ("revocation", CAP.value, "1")}
    for ref, key in keys.items():
        assert c.natural_key(ref) == key
        with pytest.raises(dataclasses.FrozenInstanceError):
            ref.operator = "x"  # type: ignore[misc,union-attr]
    assert c.natural_key(dataclasses.replace(PROVISION, kind=c.OperationKind.DEPLOYMENT_ROTATE)) == ("deployment", D1)


@pytest.mark.parametrize("over", [
    {"expected_epoch": 0}, {"expected_epoch": True}, {"expected_epoch": 1.0}, {"expected_epoch": 2**63},
    {"policy_hash": "A" * 64}, {"policy_hash": "a" * 63}, {"deployment_id": D1.upper()},
    {"deployment_id": "00000000-0000-0000-0000-000000000000"}, {"lifetime_s": 0}, {"lifetime_s": True},
    {"lifetime_s": 3600.0}, {"lifetime_s": 2**31}, {"operator": "  "}, {"operator": "a" * 65}, {"operator": "a\nb"},
    {"reason": ""}, {"reason": "r" * 501}, {"reason": None}, {"capability": "binance_rest_public"}])
def test_an_activation_reference_refuses_bad_fields(over):
    with pytest.raises(nc.ContractError):
        dataclasses.replace(ACTIVATE, **over)


def test_other_references_refuse_bad_fields():
    for over in ({"epoch": 0}, {"epoch": False}, {"operator": "\t"}, {"reason": "x" * 501}):
        with pytest.raises(nc.ContractError):
            dataclasses.replace(REVOKE, **over)
    for over in ({"deployment_id": "nope"}, {"intended_generation": 0}, {"intended_generation": True},
                 {"kind": c.OperationKind.AUTHORIZATION_REVOKE}, {"operator": ""}):
        with pytest.raises(nc.ContractError):
            dataclasses.replace(PROVISION, **over)
    assert c.DeploymentRef(c.OperationKind.DEPLOYMENT_ROTATE, D2, "a", "r", 4).intended_generation == 4


def test_a_policy_reference_needs_canonical_bytes_the_right_hash_and_a_lifetime():
    raw = nc.policy_to_canonical(policy())
    assert REGISTER.canonical == raw and REGISTER.policy_hash == nc.policy_hash(policy())
    with pytest.raises(nc.ContractError):
        c.PolicyRegisterRef(raw + b" ", REGISTER.policy_hash)
    with pytest.raises(nc.ContractError):
        c.PolicyRegisterRef(raw, "0" * 64)
    with pytest.raises(c.IncompletePolicy):  # the stored snapshot has a NOT NULL lifetime ceiling
        c.PolicyRegisterRef.of(nc.policy_to_canonical(policy(max_lifetime_s=None)))
    # an otherwise incomplete policy may still be registered; it can never authorize (see the verification tests)
    assert c.PolicyRegisterRef.of(nc.policy_to_canonical(policy(hosts=(), endpoints=()))).policy_hash


def test_no_identifier_is_generated_here():
    assert ACTIVATE == c.ActivationRef(CAP, 1, nc.policy_hash(policy()), D1, 3600, "alice", "go")
    assert not hasattr(c, "uuid4") and "random" not in SOURCE.read_text(encoding="utf-8").lower().replace("/", "")


# ---------- confirmation phrases ----------

def test_phrases_bind_the_operation_and_every_critical_field():
    assert c.confirmation_phrase(PROVISION) == f"PROVISION DEPLOYMENT {D1}"
    assert c.confirmation_phrase(dataclasses.replace(PROVISION, kind=c.OperationKind.DEPLOYMENT_ROTATE,
                                                     intended_generation=3)) == f"ROTATE DEPLOYMENT {D1} GENERATION 3"
    assert c.confirmation_phrase(REVOKE) == f"REVOKE {CAP.value} EPOCH 1"
    phrase = c.confirmation_phrase(ACTIVATE)
    for part in (CAP.value, "EPOCH 1", ACTIVATE.policy_hash, D1, "LIFETIME 3600", "ACTIVATE"):
        assert part in phrase
    changed = [dataclasses.replace(ACTIVATE, **o) for o in (
        {"expected_epoch": 2}, {"capability": Capability.BINANCE_WS_NOTIFY}, {"deployment_id": D2},
        {"policy_hash": "b" * 64}, {"lifetime_s": 60})]
    assert len({c.confirmation_phrase(r) for r in [ACTIVATE, *changed]}) == 6


def test_a_confirmation_must_match_exactly():
    phrase = c.confirmation_phrase(REVOKE)
    c.require_confirmation(REVOKE, phrase)
    for bad in (phrase.lower(), phrase + " ", " " + phrase, phrase.replace("1", "2"), "", None, 5, b"x"):
        with pytest.raises(nc.ContractError):
            c.require_confirmation(REVOKE, bad)
    with pytest.raises(nc.ContractError):
        c.confirmation_phrase(REGISTER)  # type: ignore[arg-type]  (registration grants nothing: no phrase)


# ---------- policy snapshot verification ----------

def test_a_valid_snapshot_decodes_to_the_policy():
    assert c.verify_snapshot(snap(), compiled_hash=nc.policy_hash(policy()), require_ready=True) == policy()


def test_corrupt_snapshots_are_refused_and_never_repaired():
    p = policy()
    other = policy(hosts=("z.example.test",))
    cases = [snap(canonical_policy=nc.policy_to_canonical(other)),  # bytes differ from the hash
             snap(p, policy_hash="a" * 64), snap(capability=Capability.BINANCE_WS_NOTIFY.value),
             snap(max_lifetime_s=60), snap(canonical_policy=b"{}", policy_hash=hashlib.sha256(
                 b"{}").hexdigest())]
    for bad in cases:
        with pytest.raises(c.CorruptHistory):
            c.verify_snapshot(bad)
    with pytest.raises(c.CorruptHistory):
        c.StoredSnapshot("A" * 64, CAP.value, b"x", 60)  # invalid facts cannot even be built
    with pytest.raises(c.CorruptHistory):
        c.verify_snapshot(None)  # type: ignore[arg-type]


def test_an_unsupported_schema_version_is_refused():
    raw = nc.policy_to_canonical(policy()).replace(b'"schema_version":1', b'"schema_version":2')
    with pytest.raises(c.CorruptHistory):
        c.verify_snapshot(c.StoredSnapshot(hashlib.sha256(raw).hexdigest(), CAP.value, raw, 3600))


def test_compiled_hash_and_readiness_are_separate_refusals():
    with pytest.raises(c.PolicyMismatch):
        c.verify_snapshot(snap(), compiled_hash="b" * 64)
    incomplete = snap(policy(hosts=(), endpoints=()))
    assert c.verify_snapshot(incomplete)  # storing and decoding an incomplete policy is fine
    with pytest.raises(c.IncompletePolicy):
        c.verify_snapshot(incomplete, require_ready=True)


# ---------- deployments ----------

def test_deployments_must_progress_strictly_and_stay_unique():
    rows = (dep(1), dep(3, D2))
    assert c.check_deployments(rows) == rows and c.check_deployments(()) == ()
    for bad in ((dep(2), dep(1, D2)), (dep(1), dep(1, D2)), (dep(1), dep(2, D1)), [dep(1)], (dep(1), "x")):
        with pytest.raises(c.CorruptHistory):
            c.check_deployments(bad)


def test_the_highest_generation_must_be_the_expected_identity():
    rows = (dep(1), dep(2, D2))
    assert c.require_expected_deployment(rows, DeploymentIdentity(D2)).generation == 2
    with pytest.raises(c.WrongDeployment):
        c.require_expected_deployment(rows, DeploymentIdentity(D1))  # an older generation no longer counts
    with pytest.raises(c.WrongDeployment):
        c.require_expected_deployment(rows, D2)
    with pytest.raises(c.MissingDeployment):
        c.require_expected_deployment((), DeploymentIdentity(D1))


@pytest.mark.parametrize("over", [{"generation": 0}, {"generation": True}, {"deployment_id": "x"}, {"operator": " "},
                                  {"created_at": datetime(2030, 1, 1)},
                                  {"created_at": datetime(2030, 1, 1, tzinfo=timezone(timedelta(hours=1)))}])
def test_malformed_deployment_facts_are_corrupt(over):
    with pytest.raises(c.CorruptHistory):
        dep(**over)


# ---------- authorization and revocation facts ----------

@pytest.mark.parametrize("over", [
    {"epoch": 0}, {"epoch": True}, {"capability": "nope"}, {"policy_hash": "x"}, {"deployment_id": "x"},
    {"not_before": datetime(2030, 1, 1)}, {"lifetime_s": 0}, {"lifetime_s": 3599},
    {"expires_at": NOW - timedelta(minutes=1)}, {"operator": ""}, {"reason": "r" * 501}])
def test_malformed_authorization_facts_are_corrupt(over):
    with pytest.raises(c.CorruptHistory):
        auth(**over)


def test_malformed_revocation_facts_are_corrupt():
    for over in ({"epoch": 0}, {"capability": "x"}, {"reason": " "}, {"created_at": datetime(2030, 1, 1)}):
        with pytest.raises(c.CorruptHistory):
            revocation(**over)


# ---------- permission-critical verification ----------

def test_consistent_facts_verify_but_grant_nothing():
    result = verify()
    assert (result.capability, result.epoch, result.expires_at) == (CAP, 1, NOW + timedelta(minutes=59))
    assert not any(hasattr(result, n) for n in ("allowed", "permission", "marker", "token"))


@pytest.mark.parametrize("over, error", [
    ({"snapshot": None}, c.MissingPolicy),
    ({"snapshot": snap(policy(hosts=(), endpoints=()))}, c.PolicyMismatch),  # compiled hash differs
    ({"deployments": ()}, c.MissingDeployment),
    ({"deployments": (dep(1), dep(2, D2))}, c.WrongDeployment),  # rotated: the old authorization is dead
    ({"authorization": None}, c.MissingAuthorization),
    ({"authorization": auth(deployment_id=D2)}, c.WrongDeployment),
    ({"authorization": auth(capability=Capability.BINANCE_WS_NOTIFY.value)}, c.CorruptHistory),
    ({"authorization": auth(policy_hash="b" * 64)}, c.CorruptHistory),
    ({"authorization": auth(lifetime_s=7200, expires_at=NOW + timedelta(minutes=119))}, c.CorruptHistory),
    ({"revocation": revocation()}, c.RevokedAuthorization),
    ({"revocation": revocation(epoch=2)}, c.CorruptHistory),  # a revocation of another epoch is not this one's
    ({"now": NOW + timedelta(minutes=59)}, c.ExpiredAuthorization),  # expires_at itself is already expired
    ({"now": NOW - timedelta(minutes=2)}, c.MissingAuthorization),  # not valid yet
    ({"restricted": True}, c.ActiveRestriction),
    ({"restricted": 1}, c.CorruptHistory),
    ({"now": datetime(2030, 1, 1)}, c.CorruptHistory)])
def test_each_failed_fact_gets_its_own_typed_refusal(over, error):
    with pytest.raises(error):
        verify(**over)


def test_an_incomplete_stored_policy_never_verifies():
    incomplete = policy(hosts=(), endpoints=())
    with pytest.raises(c.IncompletePolicy):
        c.verify_permission_critical(
            critical(snapshot=snap(incomplete), authorization=auth(policy_hash=nc.policy_hash(incomplete))),
            expected=DeploymentIdentity(D1), compiled_hash=nc.policy_hash(incomplete))


def test_only_the_expected_deployment_object_is_accepted():
    with pytest.raises(c.WrongDeployment):
        c.verify_permission_critical(critical(), expected=D1, compiled_hash=nc.policy_hash(policy()))  # type: ignore[arg-type]


def test_a_revoked_highest_epoch_is_not_replaced_by_an_older_one():
    # the caller supplies the HIGHEST row only: epoch 2 revoked means no authorization, whatever epoch 1 was
    with pytest.raises(c.RevokedAuthorization):
        verify(authorization=auth(2), revocation=revocation(2))
    assert verify(authorization=auth(2)).epoch == 2


# ---------- reconciliation ----------

def test_a_matching_row_is_found_and_a_missing_key_is_not_found():
    for ref, row in ((REGISTER, snap()), (PROVISION, dep()), (ACTIVATE, auth()), (REVOKE, revocation())):
        assert c.reconcile(ref, (row,)) == c.ReconciliationResult(c.Reconciled.FOUND, c.Detail.MATCH)
        assert c.reconcile(ref, ()) == c.ReconciliationResult(c.Reconciled.NOT_FOUND, c.Detail.KEY_ABSENT)


ROTATE_2 = dataclasses.replace(PROVISION, kind=c.OperationKind.DEPLOYMENT_ROTATE, intended_generation=2)


def test_a_conflicting_key_is_distinct_from_a_missing_one():
    conflicts = [(ACTIVATE, auth(operator="mallory")), (ACTIVATE, auth(lifetime_s=60, expires_at=NOW)),
                 (ACTIVATE, auth(reason="other")), (REVOKE, revocation(reason="other")),
                 (REVOKE, revocation(operator="eve")), (PROVISION, dep(operator="eve")),
                 (PROVISION, dep(reason="other")), (ROTATE_2, dep(1)),
                 (dataclasses.replace(PROVISION, kind=c.OperationKind.DEPLOYMENT_ROTATE), dep(1)),  # wrong kind
                 (PROVISION, dep(2)),  # a rotation row is never a provisioning
                 (REGISTER, snap(canonical_policy=b"x" + nc.policy_to_canonical(policy())))]
    for ref, row in conflicts:
        got = c.reconcile(ref, (row,))
        assert got == c.ReconciliationResult(c.Reconciled.INDETERMINATE, c.Detail.KEY_CONFLICT), (ref, row)
    assert c.Detail.KEY_CONFLICT != c.Detail.KEY_ABSENT


def test_an_unreadable_store_is_never_not_found():
    for cond, detail in ((c.ReadCondition.DATABASE_UNAVAILABLE, c.Detail.UNAVAILABLE),
                         (c.ReadCondition.INCOMPLETE_READ, c.Detail.INCOMPLETE),
                         (c.ReadCondition.UNRESOLVED_VISIBILITY, c.Detail.UNRESOLVED_VISIBILITY)):
        for rows in ((), (auth(),)):
            assert c.reconcile(ACTIVATE, rows, cond) == c.ReconciliationResult(c.Reconciled.INDETERMINATE, detail)
    assert c.reconcile(ACTIVATE, (), "OK").state is c.Reconciled.INDETERMINATE  # type: ignore[arg-type]


def test_contradictory_input_is_indeterminate():
    for rows in ((auth(), auth()), [auth()], None, (auth(2),), (revocation(),), ("x",), (None,)):
        assert c.reconcile(ACTIVATE, rows).state is c.Reconciled.INDETERMINATE
        assert c.reconcile(ACTIVATE, rows).detail is c.Detail.CORRUPT


def test_found_means_matching_state_not_a_proven_origin():
    # two competing operators submitting identical intents are indistinguishable: both reconcile as FOUND
    twin = c.ActivationRef(CAP, 1, ACTIVATE.policy_hash, D1, 3600, "alice", "go")
    assert c.reconcile(ACTIVATE, (auth(),)).state is c.reconcile(twin, (auth(),)).state is c.Reconciled.FOUND
    assert not hasattr(c.ReconciliationResult, "originating_invocation")
    assert c.Reconciled.FOUND.value == "FOUND" and not hasattr(c, "retry")


# ---------- full-history audit ----------

def history(**over):
    base = dict(deployments=(dep(),), snapshots=(snap(),), authorizations=(auth(1), auth(3)),
                revocations=(revocation(1),))
    base.update(over)
    return c.audit_history(base["deployments"], base["snapshots"], base["authorizations"], base["revocations"])


def test_a_consistent_history_is_counted_and_gaps_are_allowed():
    assert history() == c.AuditReport(1, 1, 2, 1)
    assert history(authorizations=(), revocations=()) == c.AuditReport(1, 1, 0, 0)


@pytest.mark.parametrize("over", [
    {"deployments": (dep(2), dep(1, D2))}, {"deployments": [dep()]},
    {"snapshots": (snap(), snap())}, {"snapshots": (snap(policy_hash="a" * 64),)},
    {"authorizations": (auth(2), auth(1))}, {"authorizations": (auth(1), auth(1))},
    {"authorizations": (auth(1, deployment_id=D2),)},  # foreign deployment reference
    {"authorizations": (auth(1, policy_hash="b" * 64),)},  # missing policy snapshot
    {"authorizations": (auth(1, capability=Capability.BINANCE_WS_NOTIFY.value),)},
    {"revocations": (revocation(2),)},  # revokes an epoch that does not exist
    {"revocations": (revocation(1), revocation(1, operator="eve"))},  # contradictory duplicate
    {"revocations": [revocation(1)]}])
def test_any_contradiction_in_the_history_is_corrupt(over):
    with pytest.raises(c.CorruptHistory):
        history(**over)


def test_epochs_are_ordered_per_capability_and_the_levels_differ():
    ws_policy = policy(Capability.BINANCE_WS_NOTIFY)
    ws = auth(1, capability=Capability.BINANCE_WS_NOTIFY.value, policy_hash=nc.policy_hash(ws_policy))
    assert history(snapshots=(snap(), snap(ws_policy)), authorizations=(auth(1), ws, auth(2))).authorizations == 3
    # the single-attempt level never looks at the rest of the history: a corrupt OLDER row is invisible to it
    assert verify().epoch == 1
    with pytest.raises(c.CorruptHistory):
        history(authorizations=(auth(1, deployment_id=D2), auth(3)))


# ---------- errors ----------

def test_errors_have_fixed_messages_and_no_automatic_retry():
    names = ["UnsupportedBackend", "MissingDeployment", "WrongDeployment", "MissingPolicy", "PolicyMismatch",
             "IncompletePolicy", "MissingAuthorization", "ExpiredAuthorization", "RevokedAuthorization",
             "ActiveRestriction", "CorruptHistory", "LockTimeout", "UnknownCommitOutcome", "OperationConflict",
             "ReconciliationIndeterminate", "StatementTimeout", "DatabaseUnavailable", "InternalSchemaMismatch"]
    for name in names:
        error = getattr(c, name)
        assert issubclass(error, c.AuthorizationOperationError) and str(error()) == error.message
        with pytest.raises(TypeError):
            error("a payload with a secret")  # no caller text can enter a message
        assert all(bad not in error.message.lower() for bad in ("http", "select ", "password", "postgres://"))
    assert len({getattr(c, n).message for n in names}) == len(names)
    assert not c.LockTimeout.requires_operator and not c.ActiveRestriction.requires_operator
    assert not c.StatementTimeout.requires_operator and not c.DatabaseUnavailable.requires_operator
    assert c.InternalSchemaMismatch.requires_operator
    assert c.UnknownCommitOutcome.requires_operator and c.CorruptHistory.requires_operator
    assert not any(hasattr(c, n) for n in ("retry", "retryable", "RETRY"))


def test_stored_fact_errors_do_not_leak_the_values():
    try:
        auth(reason="x" * 600)
    except c.CorruptHistory as exc:
        assert "xxx" not in str(exc) and str(exc) == c.CorruptHistory.message


# ---------- purity of the module itself ----------

def test_the_module_is_pure_and_exposes_no_database_or_permission_surface():
    tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported |= {a.name for a in node.names}
        elif isinstance(node, ast.ImportFrom):
            imported.add(node.module or "")
    assert imported <= {"hashlib", "re", "dataclasses", "datetime", "enum", "types", "typing",
                        "tradeplat.market_data.network_capabilities"}
    calls = {n.func.id for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)}
    attrs = {n.func.attr for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)}
    assert not calls & {"open", "print", "input", "exec", "eval", "__import__", "getattr", "setattr"}
    assert not attrs & {"now", "utcnow", "today", "getenv", "environ", "urandom", "connect", "execute", "begin"}
    text = SOURCE.read_text(encoding="utf-8")
    for needle in ("network_authorization", "network_deployment", "network_policy_snapshot", "sqlalchemy",
                   "provider_gate", "provider_clearance", "os.environ", "getenv", "socket", "httpx"):
        assert needle not in text, needle
    public = {n for n in dir(c) if not n.startswith("_")}
    assert not {n for n in public if any(w in n.lower() for w in ("session", "connection", "engine", "transport",
                                                                  "grant", "activate_", "authorize"))}


def test_only_the_repositories_and_their_shared_helper_import_the_pure_contract():
    users = sorted(p.relative_to(ROOT).as_posix() for p in (ROOT / "tradeplat").rglob("*.py")
                   if p != SOURCE and "network_authorization_contract" in p.read_text(encoding="utf-8"))
    assert users == ["tradeplat/market_data/_network_repository_txn.py",
                     "tradeplat/market_data/network_authorization_repository.py",
                     "tradeplat/market_data/network_cli.py",  # D-038: the operator's on/off commands
                     "tradeplat/market_data/network_deployment_repository.py",
                     "tradeplat/market_data/network_permission_contract.py",  # C8e-5b: pure composition, no I/O
                     "tradeplat/market_data/network_policy_repository.py",
                     "tradeplat/market_data/network_request_gate.py"]  # C8e-5c-B: the capability gate, check path only


def test_an_unknown_commit_can_carry_its_reference_for_reconciliation():
    err = c.UnknownCommitOutcome().with_ref(REGISTER)
    assert err.ref is REGISTER and str(err) == c.UnknownCommitOutcome.message
    assert c.CorruptHistory().ref is None


def test_snapshot_of_derives_everything_from_the_decoded_bytes():
    got = c.snapshot_of(REGISTER)
    assert got == snap() and got.capability == CAP.value and got.max_lifetime_s == 3600
    with pytest.raises(nc.ContractError):
        c.snapshot_of("x")  # type: ignore[arg-type]


def test_public_validators_use_the_schema_limits():
    assert c.validate_operator("a" * 64) and c.validate_reason("r" * 500) and c.validate_policy_hash("a" * 64)
    for call, bad in ((c.validate_operator, "a" * 65), (c.validate_operator, " "), (c.validate_reason, "r" * 501),
                      (c.validate_policy_hash, "A" * 64), (c.validate_policy_hash, 5)):
        with pytest.raises(nc.ContractError):
            call(bad)


def test_a_deployment_reference_ties_its_kind_to_the_generation():
    prov, rot = c.OperationKind.DEPLOYMENT_PROVISION, c.OperationKind.DEPLOYMENT_ROTATE
    assert c.DeploymentRef(prov, D1, "a", "r", 1).intended_generation == 1
    assert c.DeploymentRef(rot, D2, "a", "r", 2).intended_generation == 2
    for kind, gen in ((prov, 2), (prov, 7), (rot, 1)):
        with pytest.raises(nc.ContractError):
            c.DeploymentRef(kind, D1, "a", "r", gen)
    assert c.kind_fits_generation(prov, 1) and not c.kind_fits_generation(prov, 2)
    assert c.kind_fits_generation(rot, 5) and not c.kind_fits_generation(rot, 1)


def test_a_matching_rotation_row_reconciles_and_a_matching_provision_row_too():
    rot = c.DeploymentRef(c.OperationKind.DEPLOYMENT_ROTATE, D2, "alice", "next")
    assert c.reconcile(rot, (dep(2, D2, operator="alice", reason="next"),)).state is c.Reconciled.FOUND
    assert c.reconcile(PROVISION, (dep(1),)).state is c.Reconciled.FOUND


# ---------- C8e-4b: pure activation and revocation decisions ----------

R = c.RestrictionState
EXPECTED = DeploymentIdentity(D1)
LOW_US = datetime(2030, 1, 1, 12, 0, 0, 123456, tzinfo=UTC)


def act_ref(cap: Capability = CAP, epoch: int = 1, **over: object) -> c.ActivationRef:
    base: dict[str, object] = dict(capability=cap, expected_epoch=epoch, policy_hash=nc.policy_hash(policy(cap)),
                                   deployment_id=D1, lifetime_s=3600, operator="alice", reason="go")
    base.update(over)
    return c.ActivationRef(**base)  # type: ignore[arg-type]


def plan(**over: object) -> c.ActivationPlan:
    cap = over.pop("cap", CAP)  # type: ignore[arg-type]
    base: dict[str, object] = dict(
        ref=act_ref(cap), expected_deployment=EXPECTED, compiled_policy=policy(cap), snapshot=snap(policy(cap)),
        deployments=(dep(),), existing_same_key=None, highest_authorization=None, highest_revocation=None,
        restriction=R.CLEAR, now=NOW)
    base.update(over)
    return c.plan_activation(**base)  # type: ignore[arg-type]


def stored(cap: Capability = CAP, epoch: int = 1, **over: object) -> c.StoredAuthorization:
    base: dict[str, object] = dict(capability=cap.value, policy_hash=nc.policy_hash(policy(cap)))
    return auth(epoch, **{**base, **over})


@pytest.mark.parametrize("cap", list(Capability))
def test_first_activation_plans_an_insert_for_every_capability(cap):
    got = plan(cap=cap, now=LOW_US)
    assert (got.kind, got.created, got.epoch, got.capability) == (c.PlanKind.INSERT, True, 1, cap)
    assert got.not_before == LOW_US and got.expires_at == LOW_US + timedelta(seconds=3600)
    assert (got.is_highest, got.revoked, got.deployment_current, got.restricted_now) == (True, False, True, False)


def test_exact_microsecond_arithmetic_and_no_clock():
    got = plan(now=LOW_US, ref=act_ref(lifetime_s=1))
    assert got.expires_at - got.not_before == timedelta(seconds=1) and got.expires_at.microsecond == 123456
    with pytest.raises(nc.ContractError):
        plan(now=datetime(2030, 1, 1))
    with pytest.raises(nc.ContractError):
        plan(now=datetime(2030, 1, 1, tzinfo=timezone(timedelta(hours=1))))
    with pytest.raises(nc.ContractError):
        plan(now="2030")


def test_second_activation_is_epoch_two_after_any_state_of_the_first():
    for rev in (None, revocation(1)):
        got = plan(ref=act_ref(epoch=2), highest_authorization=auth(1), highest_revocation=rev)
        assert got.kind is c.PlanKind.INSERT and got.epoch == 2
    expired = auth(1, not_before=NOW - timedelta(days=2), expires_at=NOW - timedelta(days=1) + timedelta(seconds=0),
                   lifetime_s=86400)
    assert plan(ref=act_ref(epoch=2), highest_authorization=expired).epoch == 2


@pytest.mark.parametrize("epoch,highest", [(1, 1), (2, 2), (3, 1), (1, 2), (5, None), (2, None)])
def test_stale_or_gapped_epochs_conflict(epoch, highest):
    kw = {} if highest is None else {"highest_authorization": auth(highest)}
    with pytest.raises(c.OperationConflict):
        plan(ref=act_ref(epoch=epoch), **kw)


def test_epoch_overflow_conflicts():
    top = 2**63 - 1
    with pytest.raises(c.OperationConflict):
        plan(ref=act_ref(epoch=top), highest_authorization=auth(top))
    assert plan(ref=act_ref(epoch=top), highest_authorization=auth(top - 1)).epoch == top


def test_lifetime_ceiling_is_the_stored_maximum():
    assert plan(ref=act_ref(lifetime_s=3600)).lifetime_s == 3600
    with pytest.raises(c.OperationConflict):
        plan(ref=act_ref(lifetime_s=3601))
    with pytest.raises(nc.ContractError):
        act_ref(lifetime_s=0)


def test_a_date_beyond_the_calendar_conflicts():
    with pytest.raises(c.OperationConflict):
        plan(now=datetime(9999, 12, 31, 23, 59, tzinfo=UTC))


def test_deployment_facts():
    with pytest.raises(c.MissingDeployment):
        plan(deployments=())
    with pytest.raises(c.WrongDeployment):
        plan(deployments=(dep(1, D1), dep(2, D2)))  # highest is D2, expected D1
    with pytest.raises(c.WrongDeployment):
        plan(expected_deployment=DeploymentIdentity(D2))  # ref names D1
    with pytest.raises(c.CorruptHistory):
        plan(deployments=(dep(2, D1), dep(1, D2)))
    with pytest.raises(nc.ContractError):
        plan(expected_deployment=D1)


def test_policy_facts():
    with pytest.raises(c.MissingPolicy):
        plan(snapshot=None)
    other = policy(hosts=("b.example.test",))
    with pytest.raises(c.PolicyMismatch):
        plan(compiled_policy=other)  # compiled hash differs from ref.policy_hash
    with pytest.raises(c.PolicyMismatch):
        plan(snapshot=snap(other))  # stored snapshot is another policy
    with pytest.raises(c.PolicyMismatch):
        plan(compiled_policy=policy(Capability.COINGECKO_REST_METADATA))
    bare = policy(budget_per_min=None)
    with pytest.raises(c.IncompletePolicy):
        plan(compiled_policy=bare)
    with pytest.raises(c.CorruptHistory):
        plan(snapshot=snap(policy_hash="0" * 64))  # bytes do not hash to the stored hash
    with pytest.raises(nc.ContractError):
        plan(compiled_policy="policy")
    with pytest.raises(nc.ContractError):
        plan(ref="ref")


def test_corrupt_highest_authorization_blocks_a_new_epoch():
    with pytest.raises(c.CorruptHistory):
        plan(ref=act_ref(epoch=2), highest_authorization=auth(1, capability=Capability.BINANCE_WS_NOTIFY.value))
    with pytest.raises(c.CorruptHistory):
        plan(ref=act_ref(epoch=2), highest_authorization="row")
    with pytest.raises(c.CorruptHistory):
        plan(ref=act_ref(epoch=2), highest_authorization=auth(1), highest_revocation=revocation(2))
    with pytest.raises(c.CorruptHistory):
        plan(highest_revocation=revocation(1))  # a revocation without an authorization
    with pytest.raises(c.CorruptHistory):
        c.StoredAuthorization(**{**dataclasses.asdict(auth()), "lifetime_s": 1})  # window disagrees with lifetime


def test_restrictions_manual_refuses_ban_and_cooldown_inform():
    with pytest.raises(c.ActiveRestriction):
        plan(restriction=R.MANUAL_BLOCK)
    assert plan(restriction=R.BAN).restricted_now is True and plan(restriction=R.COOLDOWN).restricted_now is True
    assert plan(restriction=R.CLEAR).restricted_now is False
    with pytest.raises(nc.ContractError):
        plan(restriction="CLEAR")


def test_existing_matching_record_is_returned_even_during_manual_block():
    row = stored()
    got = plan(existing_same_key=row, highest_authorization=row, restriction=R.MANUAL_BLOCK)
    assert (got.kind, got.created, got.not_before, got.expires_at) == (c.PlanKind.EXISTING, False, row.not_before,
                                                                    row.expires_at)
    assert got.is_highest and got.revoked is False and got.deployment_current and not got.restricted_now
    assert plan(existing_same_key=row, highest_authorization=row, highest_revocation=revocation(1)).revoked is True


@pytest.mark.parametrize("field,value", [("policy_hash", "1" * 64), ("deployment_id", D2), ("lifetime_s", 1800),
                                         ("operator", "carol"), ("reason", "other")])
def test_existing_key_with_any_difference_conflicts(field, value):
    row = stored(**{field: value, **({"expires_at": NOW - timedelta(minutes=1) + timedelta(seconds=1800)}
                                     if field == "lifetime_s" else {})})
    with pytest.raises(c.OperationConflict):
        plan(existing_same_key=row, highest_authorization=row)


def test_historical_matching_record_after_rotation_is_not_current_and_not_revived():
    row = stored()
    got = plan(existing_same_key=row, highest_authorization=row, deployments=(dep(1, D1), dep(2, D2)),
               expected_deployment=DeploymentIdentity(D2))
    assert got.kind is c.PlanKind.EXISTING and got.deployment_current is False and not got.created
    # a NEW epoch for the old deployment is refused
    with pytest.raises(c.WrongDeployment):
        plan(ref=act_ref(epoch=2), highest_authorization=row, deployments=(dep(1, D1), dep(2, D2)),
             expected_deployment=DeploymentIdentity(D2))


def test_existing_key_that_is_superseded_reports_it_without_a_new_epoch():
    old, new = stored(epoch=1), stored(epoch=2)
    got = plan(ref=act_ref(epoch=1), existing_same_key=old, highest_authorization=new)
    assert got.kind is c.PlanKind.EXISTING and got.is_highest is False and got.revoked is None


def test_existing_key_inconsistencies_are_corrupt_never_repaired():
    row = stored()
    with pytest.raises(c.CorruptHistory):
        plan(existing_same_key=row)  # no highest supplied
    with pytest.raises(c.CorruptHistory):
        plan(existing_same_key=row, highest_authorization=stored(epoch=1, operator="zed"))  # same epoch, other row
    with pytest.raises(c.CorruptHistory):
        plan(ref=act_ref(epoch=2), existing_same_key=stored(epoch=2), highest_authorization=stored(epoch=1))
    with pytest.raises(c.CorruptHistory):
        plan(existing_same_key=stored(epoch=2), highest_authorization=stored(epoch=2))  # key epoch differs
    with pytest.raises(c.CorruptHistory):
        plan(existing_same_key=row, highest_authorization=row, deployments=())


def test_plans_are_deterministic_frozen_and_carry_no_permission():
    assert plan() == plan()
    got = plan()
    with pytest.raises(dataclasses.FrozenInstanceError):
        got.epoch = 9  # type: ignore[misc]
    names = {f.name for f in dataclasses.fields(c.ActivationPlan)} | {f.name for f in dataclasses.fields(
        c.RevocationPlan)} | {f.name for f in dataclasses.fields(c.StatusVerdict)}
    assert not {n for n in names if any(w in n for w in ("token", "allow", "permit", "transport", "gate", "grant"))}


# ----- revocation -----

def test_revoking_current_older_and_expired_epochs():
    cur = c.plan_revocation(REVOKE, auth(1), None, 1)
    assert (cur.kind, cur.created, cur.epoch_is_highest, cur.superseded) == (c.PlanKind.INSERT, True, True, False)
    old = c.plan_revocation(REVOKE, auth(1), None, 2)
    assert old.created and not old.epoch_is_highest and old.superseded
    expired = auth(1, not_before=NOW - timedelta(days=2), expires_at=NOW - timedelta(days=2) + timedelta(seconds=60),
                   lifetime_s=60)
    assert c.plan_revocation(REVOKE, expired, None, 1).created


def test_revocation_repeat_conflict_and_missing():
    same = c.plan_revocation(REVOKE, auth(1), revocation(1), 1)
    assert same.kind is c.PlanKind.EXISTING and not same.created
    with pytest.raises(c.OperationConflict):
        c.plan_revocation(REVOKE, auth(1), revocation(1, operator="carol"), 1)
    with pytest.raises(c.OperationConflict):
        c.plan_revocation(REVOKE, auth(1), revocation(1, reason="other"), 1)
    with pytest.raises(c.MissingAuthorization):
        c.plan_revocation(REVOKE, None, None, 1)
    with pytest.raises(nc.ContractError):
        c.plan_revocation("ref", auth(1), None, 1)  # type: ignore[arg-type]


@pytest.mark.parametrize("a,e,h", [
    (auth(2), None, 2), (auth(1, capability=Capability.BINANCE_WS_NOTIFY.value), None, 1),
    (auth(1), revocation(2), 1), (auth(1), None, 0), (auth(1), None, True), ("row", None, 1)])
def test_revocation_inconsistent_facts_are_corrupt(a, e, h):
    with pytest.raises(c.CorruptHistory):
        c.plan_revocation(REVOKE, a, e, h)


def test_revoking_an_older_epoch_leaves_the_newer_one_effective():
    c.plan_revocation(REVOKE, auth(1), None, 2)
    newer = c.status_verdict(critical(authorization=auth(2), revocation=None), expected=EXPECTED,
                             compiled_hash=nc.policy_hash(policy()))
    assert newer.code is c.StatusCode.EFFECTIVE


# ----- status verdict -----

def verdict(**over: object) -> c.StatusVerdict:
    return c.status_verdict(critical(**over), expected=EXPECTED, compiled_hash=nc.policy_hash(policy()))


def test_status_distinguishes_every_cause():
    cases = [({}, c.StatusCode.EFFECTIVE), ({"authorization": None}, c.StatusCode.MISSING_AUTHORIZATION),
             ({"snapshot": None}, c.StatusCode.MISSING_POLICY), ({"deployments": ()}, c.StatusCode.MISSING_DEPLOYMENT),
             ({"deployments": (dep(1), dep(2, D2))}, c.StatusCode.WRONG_DEPLOYMENT),
             ({"snapshot": snap(policy(hosts=("b.example.test",)))}, c.StatusCode.POLICY_MISMATCH),
             ({"authorization": auth(not_before=NOW + timedelta(seconds=1), expires_at=NOW + timedelta(hours=1)
                                     + timedelta(seconds=1))}, c.StatusCode.NOT_YET_VALID),
             ({"authorization": auth(expires_at=NOW, not_before=NOW - timedelta(hours=1))}, c.StatusCode.EXPIRED),
             ({"revocation": revocation(1)}, c.StatusCode.REVOKED),
             ({"restricted": True}, c.StatusCode.ACTIVE_RESTRICTION),
             ({"snapshot": snap(policy_hash="0" * 64)}, c.StatusCode.CORRUPT_HISTORY),
             ({"now": None}, c.StatusCode.TIME_UNAVAILABLE)]
    for over, code in cases:
        got = verdict(**over)
        assert got.code is code and got.effective is (code is c.StatusCode.EFFECTIVE), over


def test_status_keeps_record_restriction_and_deployment_facts_separate():
    got = verdict(restricted=True)
    assert got.record_exists and not got.effective and got.restricted is True and got.deployment_current is True
    got = verdict(deployments=(dep(1), dep(2, D2)))
    assert got.record_exists and got.deployment_current is False and got.restricted is False
    assert verdict(authorization=None).record_exists is False
    assert verdict(now=None).record_exists is True


def test_status_expiry_boundary_is_exclusive():
    last = NOW + timedelta(microseconds=1)
    assert verdict(authorization=auth(expires_at=last, not_before=last - timedelta(hours=1),
                                      lifetime_s=3600)).effective
    assert verdict(authorization=auth(expires_at=NOW, not_before=NOW - timedelta(hours=1))).code is c.StatusCode.EXPIRED
    assert verdict(authorization=auth(not_before=NOW, expires_at=NOW + timedelta(hours=1))).effective


def test_status_garbage_is_corrupt_not_a_crash():
    got = c.status_verdict("facts", expected=EXPECTED, compiled_hash="x")  # type: ignore[arg-type]
    assert got.code is c.StatusCode.CORRUPT_HISTORY and not got.effective and not got.record_exists


@pytest.mark.parametrize("bad_snapshot", [None, snap(policy(hosts=("b.example.test",))), snap(policy_hash="0" * 64)])
def test_existing_record_is_identified_without_a_usable_snapshot_and_never_called_effective(bad_snapshot):
    row = stored()
    got = plan(existing_same_key=row, highest_authorization=row, snapshot=bad_snapshot)
    assert got.kind is c.PlanKind.EXISTING and not got.created
    assert not {f.name for f in dataclasses.fields(c.ActivationPlan)} & {"effective", "valid", "usable"}
    verdict_now = verdict(snapshot=bad_snapshot, authorization=row)
    assert verdict_now.record_exists and not verdict_now.effective
