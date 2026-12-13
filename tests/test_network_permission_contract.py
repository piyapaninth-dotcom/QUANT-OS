"""The pure request-permission composition (M2-C8e-5b): offline, no database, no clock, no network."""
import ast
import copy
import dataclasses
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from tradeplat.market_data import network_authorization_contract as c
from tradeplat.market_data import network_capabilities as nc
from tradeplat.market_data import network_permission_contract as pc
from tradeplat.market_data.network_capabilities import Capability, DeploymentIdentity
from tradeplat.market_data.network_permission_contract import PermissionRefusalCode as Code

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "tradeplat" / "market_data" / "network_permission_contract.py"
NOW = datetime(2030, 1, 1, 12, 0, tzinfo=UTC)
D1 = "123e4567-e89b-42d3-a456-426614174000"
D2 = "123e4567-e89b-42d3-a456-426614174001"
ENDPOINT = "/v1/one"
CAPS = list(Capability)
LATE = NOW + timedelta(days=1)


def policy(cap: Capability = Capability.BINANCE_REST_PUBLIC, **over: object) -> nc.CapabilityPolicy:
    base: dict[str, object] = dict(
        schema_version=1, capability=cap, provider=nc.PROVIDER_OF[cap], protocol=nc.PROTOCOL_OF[cap],
        hosts=("a.example.test",), endpoints=("/v1/one", "/v1/two"), budget_per_min=10, request_timeout_ms=2000,
        connect_timeout_ms=1000, max_body_bytes=5000, max_lifetime_s=3600)
    base.update(over)
    return nc.CapabilityPolicy(**base)  # type: ignore[arg-type]


def request(cap: Capability = Capability.BINANCE_REST_PUBLIC, **over: object) -> pc.AttemptRequest:
    base: dict[str, object] = dict(capability=cap, provider=nc.PROVIDER_OF[cap], protocol=nc.PROTOCOL_OF[cap],
                                   endpoint=ENDPOINT, expected_deployment=DeploymentIdentity(D1))
    base.update(over)
    return pc.AttemptRequest(**base)  # type: ignore[arg-type]


def facts(p: nc.CapabilityPolicy | None = None, **over: object) -> c.CriticalFacts:
    p = p or policy()
    raw = nc.policy_to_canonical(p)
    snapshot = c.StoredSnapshot(nc.policy_hash(p), p.capability.value, raw, p.max_lifetime_s or 1)
    authorization = c.StoredAuthorization(
        capability=p.capability.value, epoch=1, policy_hash=nc.policy_hash(p), deployment_id=D1,
        not_before=NOW - timedelta(minutes=1), expires_at=NOW + timedelta(minutes=59), lifetime_s=3600,
        operator="alice", reason="go", created_at=NOW)
    deployment = c.StoredDeployment(1, D1, "alice", "first", NOW)
    base: dict[str, object] = dict(capability=p.capability, now=NOW, snapshot=snapshot, deployments=(deployment,),
                                   authorization=authorization, revocation=None, restricted=False)
    base.update(over)
    return c.CriticalFacts(**base)  # type: ignore[arg-type]


def refusal(p: object, r: object, f: object) -> Code:
    with pytest.raises(pc.PermissionRefusal) as caught:
        pc.check_capability_attempt(p, r, f)  # type: ignore[arg-type]
    return caught.value.code


# ---------- the accepted path ----------

@pytest.mark.parametrize("cap", CAPS)
def test_valid_facts_give_evidence_for_each_exact_capability(cap):
    p = policy(cap)
    result = pc.check_capability_attempt(p, request(cap), facts(p))
    assert result == pc.AttemptVerification(cap, ENDPOINT, nc.policy_hash(p), 1, NOW, NOW + timedelta(minutes=59))


def test_the_policy_hash_is_derived_from_the_policy_and_not_supplied():
    p = policy()
    assert pc.check_capability_attempt(p, request(), facts(p)).policy_hash == nc.policy_hash(p)
    assert "policy_hash" not in {f.name for f in dataclasses.fields(pc.AttemptRequest)}


def test_the_result_is_evidence_it_has_no_truth_value_and_no_permission_fields():
    result = pc.check_capability_attempt(policy(), request(), facts())
    with pytest.raises(TypeError):
        bool(result)
    with pytest.raises(TypeError):
        if result:  # noqa: SIM102  (the accidental truthiness check this type exists to stop)
            pass
    names = {f.name for f in dataclasses.fields(pc.AttemptVerification)}
    assert not {n for n in names if any(w in n for w in ("token", "grant", "gate", "credential", "transport",
                                                          "permission", "authorized"))}
    with pytest.raises(dataclasses.FrozenInstanceError):
        result.epoch = 2  # type: ignore[misc]


def test_the_same_inputs_give_the_same_result_and_nothing_is_mutated():
    p, r, f = policy(), request(), facts()
    before = copy.deepcopy((p, r, f))
    assert pc.check_capability_attempt(p, r, f) == pc.check_capability_attempt(p, r, f)
    assert (p, r, f) == before


def test_only_the_supplied_time_decides():
    p = policy()
    later = facts(p, now=NOW + timedelta(hours=1))  # the real present is irrelevant: this is after expiry
    assert refusal(p, request(), later) is Code.EXPIRED
    assert pc.check_capability_attempt(p, request(), facts(p, now=NOW - timedelta(seconds=30))).epoch == 1


# ---------- request validation ----------

def test_a_request_that_is_not_an_attempt_request_is_refused():
    assert refusal(policy(), object(), facts()) is Code.INVALID_REQUEST
    assert refusal(policy(), None, facts()) is Code.INVALID_REQUEST


@pytest.mark.parametrize("over", [dict(capability="binance_rest_public"), dict(provider=1), dict(protocol=None),
                                  dict(endpoint=""), dict(endpoint="/" + "a" * 200), dict(endpoint=b"/v1/one"),
                                  dict(expected_deployment=D1)])
def test_a_malformed_request_cannot_be_constructed(over):
    with pytest.raises(nc.ContractError):
        request(**over)


@pytest.mark.parametrize("bad", [None, object(), "policy"])
def test_something_that_is_not_a_policy_is_an_incomplete_policy(bad):
    assert refusal(bad, request(), facts()) is Code.INCOMPLETE_POLICY


@pytest.mark.parametrize("over", [dict(hosts=()), dict(endpoints=()), dict(budget_per_min=None),
                                  dict(request_timeout_ms=None), dict(max_body_bytes=None),
                                  dict(max_lifetime_s=None), dict(schema_version=2)])
def test_an_incomplete_or_invalid_policy_is_refused(over):
    assert refusal(policy(**over), request(), facts()) is Code.INCOMPLETE_POLICY


@pytest.mark.parametrize("cap", CAPS)
def test_another_capabilitys_request_is_refused(cap):
    other = next(x for x in CAPS if x is not cap)
    assert refusal(policy(cap), request(other), facts(policy(cap))) is Code.WRONG_CAPABILITY


@pytest.mark.parametrize("cap", CAPS)
def test_a_policy_of_another_capability_is_refused_even_when_request_and_facts_agree(cap):
    other = next(x for x in CAPS if x is not cap)
    assert refusal(policy(other), request(cap), facts(policy(cap))) is Code.WRONG_CAPABILITY


@pytest.mark.parametrize("cap", CAPS)
def test_facts_of_another_capability_cannot_be_inherited(cap):
    other = next(x for x in CAPS if x is not cap)
    assert refusal(policy(cap), request(cap), facts(policy(other))) is Code.WRONG_CAPABILITY


def test_an_authorization_row_of_another_capability_is_corrupt_not_inherited():
    p = policy()
    other_row = dataclasses.replace(facts(p).authorization, capability=Capability.COINGECKO_REST_METADATA.value)
    assert refusal(p, request(), facts(p, authorization=other_row)) is Code.CORRUPT_FACTS


@pytest.mark.parametrize("cap", CAPS)
def test_the_policys_own_provider_and_protocol_are_bound_to_the_capability(cap):
    # request.provider == PROVIDER_OF[cap] (checked in the function) and policy.provider == PROVIDER_OF[cap] (checked by
    # the policy validation inside activation_readiness), so request == policy follows; proven here, not re-coded
    other = next(x for x in CAPS if x is not cap)
    for over in (dict(provider=nc.PROVIDER_OF[other]), dict(protocol=nc.PROTOCOL_OF[other]), dict(provider="x"),
                 dict(protocol="http")):
        bad = policy(cap, **over)
        if over.get("provider") == nc.PROVIDER_OF[cap] or over.get("protocol") == nc.PROTOCOL_OF[cap]:
            continue  # a sibling capability of the same provider or protocol: that value is the correct one
        # the endpoint is in the policy and the request is perfectly formed: only the policy's own binding is wrong
        assert ENDPOINT in bad.endpoints
        assert refusal(bad, request(cap), facts(policy(cap))) is Code.INCOMPLETE_POLICY
    good = policy(cap)
    assert good.provider == request(cap).provider and good.protocol == request(cap).protocol
    assert pc.check_capability_attempt(good, request(cap), facts(good)).capability is cap


@pytest.mark.parametrize("cap", CAPS)
def test_provider_and_protocol_must_belong_to_the_capability(cap):
    p = policy(cap)
    wrong = "coingecko" if nc.PROVIDER_OF[cap] == "binance" else "binance"
    assert refusal(p, request(cap, provider=wrong), facts(p)) is Code.WRONG_PROVIDER
    assert refusal(p, request(cap, provider="Binance"), facts(p)) is Code.WRONG_PROVIDER  # no case folding
    other_proto = "wss" if nc.PROTOCOL_OF[cap] == "https" else "https"
    assert refusal(p, request(cap, protocol=other_proto), facts(p)) is Code.WRONG_PROTOCOL
    assert refusal(p, request(cap, protocol="HTTPS"), facts(p)) is Code.WRONG_PROTOCOL


@pytest.mark.parametrize("endpoint", ["/v1/one?x=1", "/v1/one#a", "/v1/one/", "/V1/ONE", "/v1/*", "/v1", "/v1/on",
                                      "/v1/one/extra", "v1/one", " /v1/one", "/v1/one ", "//v1/one", "/v1/three",
                                      "https://a.example.test/v1/one"])
def test_only_an_exact_canonical_endpoint_of_the_policy_is_accepted(endpoint):
    assert refusal(policy(), request(endpoint=endpoint), facts()) is Code.UNKNOWN_ENDPOINT


def test_an_endpoint_of_one_capabilitys_policy_does_not_carry_over_to_another():
    a = policy(Capability.BINANCE_REST_PUBLIC, endpoints=("/v1/one",))
    b = policy(Capability.COINGECKO_REST_METADATA, endpoints=("/v1/two",))
    stray = request(Capability.COINGECKO_REST_METADATA, endpoint="/v1/one")
    assert refusal(b, stray, facts(b)) is Code.UNKNOWN_ENDPOINT
    assert pc.check_capability_attempt(a, request(endpoint="/v1/one"), facts(a)).endpoint == "/v1/one"


def test_request_checks_come_before_the_authorization_facts():
    # the facts are garbage, yet the request-specific refusal is reported: nothing about them is trusted or read
    assert refusal(policy(), request(endpoint="/nope"), object()) is Code.UNKNOWN_ENDPOINT
    assert refusal(policy(), request(), object()) is Code.CORRUPT_FACTS


# ---------- delegation to the authoritative verifier ----------

AUTH = facts().authorization


@pytest.mark.parametrize("over, code", [
    (dict(snapshot=None), Code.MISSING_POLICY),
    (dict(deployments=()), Code.MISSING_DEPLOYMENT),
    (dict(authorization=None), Code.MISSING_AUTHORIZATION),
    (dict(revocation=c.StoredRevocation("binance_rest_public", 1, "bob", "stop", NOW)), Code.REVOKED),
    (dict(now=NOW + timedelta(minutes=59)), Code.EXPIRED),  # exclusive expiry
    (dict(now=NOW + timedelta(days=1)), Code.EXPIRED),
    (dict(now=NOW - timedelta(minutes=2)), Code.MISSING_AUTHORIZATION),  # not valid yet counts as none
    (dict(restricted=True), Code.ACTIVE_RESTRICTION),
    (dict(deployments=(c.StoredDeployment(1, D1, "a", "r", NOW), c.StoredDeployment(2, D2, "a", "r", NOW))),
     Code.WRONG_DEPLOYMENT),
    (dict(authorization=dataclasses.replace(AUTH, policy_hash="a" * 64)), Code.CORRUPT_FACTS),
])
def test_persisted_facts_are_judged_by_the_authoritative_verifier(over, code):
    assert refusal(policy(), request(), facts(**over)) is code


def test_the_boundaries_are_the_verifiers_not_a_second_copy():
    p = policy()
    assert pc.check_capability_attempt(p, request(), facts(p, now=NOW - timedelta(minutes=1))).epoch == 1  # not_before
    assert refusal(p, request(), facts(p, now=NOW + timedelta(minutes=59))) is Code.EXPIRED


def test_the_expected_deployment_comes_from_the_request():
    p = policy()
    assert refusal(p, request(expected_deployment=DeploymentIdentity(D2)), facts(p)) is Code.WRONG_DEPLOYMENT


def test_a_policy_that_differs_from_the_authorized_snapshot_is_a_mismatch():
    stored = policy()
    compiled = policy(endpoints=("/v1/one", "/v1/three", "/v1/two"))
    assert refusal(compiled, request(), facts(stored)) is Code.POLICY_MISMATCH


def test_a_corrupt_stored_snapshot_is_refused():
    p = policy()
    other = nc.policy_to_canonical(policy(hosts=("b.example.test",)))
    bad = dataclasses.replace(facts(p).snapshot, canonical_policy=other)
    assert refusal(p, request(), facts(p, snapshot=bad)) is Code.CORRUPT_FACTS


def test_a_typed_verifier_error_that_is_not_listed_still_refuses(monkeypatch):
    unknown = c._error("SomethingNew", "x")  # noqa: SLF001  (a verifier error this module has never heard of)

    def boom(*_a, **_k):
        raise unknown()
    monkeypatch.setattr(pc, "verify_permission_critical", boom)
    assert refusal(policy(), request(), facts()) is Code.CORRUPT_FACTS


def test_a_programming_error_is_not_turned_into_a_refusal(monkeypatch):
    def boom(*_a, **_k):
        raise RuntimeError("a bug")
    monkeypatch.setattr(pc, "verify_permission_critical", boom)
    with pytest.raises(RuntimeError):
        pc.check_capability_attempt(policy(), request(), facts())


def verifier_errors() -> list[type]:
    return [v for v in vars(c).values()
            if isinstance(v, type) and issubclass(v, c.AuthorizationOperationError)
            and v is not c.AuthorizationOperationError]


def test_every_known_verifier_error_refuses_and_none_leaks_or_chains(monkeypatch):
    classes = verifier_errors()
    assert len(classes) >= 15  # the contract's whole family, not a hand-picked few
    for cls in classes:
        def boom(*_a, _cls=cls, **_k):
            raise _cls()
        monkeypatch.setattr(pc, "verify_permission_critical", boom)
        with pytest.raises(pc.PermissionRefusal) as caught:
            pc.check_capability_attempt(policy(), request(), facts())
        err = caught.value
        assert err.code in Code and str(err) == pc.MESSAGES[err.code], cls
        assert err.__cause__ is None and err.__context__ is None, cls
        mapped = pc._CODE_OF.get(cls)  # noqa: SLF001
        assert err.code is (mapped or Code.CORRUPT_FACTS), cls
    assert {pc._CODE_OF[k] for k in pc._CODE_OF} <= set(Code)  # noqa: SLF001


def test_no_caller_supplied_text_reaches_a_refusal():
    secret = "/SECRET-endpoint-" + "x" * 20
    with pytest.raises(pc.PermissionRefusal) as caught:
        pc.check_capability_attempt(policy(), request(endpoint=secret, provider="p-SECRET"), facts())
    for text in (str(caught.value), repr(caught.value), str(caught.value.args)):
        assert "SECRET" not in text
    with pytest.raises(pc.PermissionRefusal) as caught:
        pc.check_capability_attempt(policy(hosts=("secret.example.test",), budget_per_min=None), request(), facts())
    assert "secret" not in str(caught.value).lower()


def test_a_refusal_has_fixed_text_and_hides_the_underlying_error():
    with pytest.raises(pc.PermissionRefusal) as caught:
        pc.check_capability_attempt(policy(), request(), facts(authorization=None))
    err = caught.value
    assert str(err) == pc.MESSAGES[Code.MISSING_AUTHORIZATION]
    assert err.__cause__ is None and err.__context__ is None
    assert err.requires_operator is True
    assert set(pc.MESSAGES) == set(Code)
    for text in pc.MESSAGES.values():
        assert not any(w in text.lower() for w in ("http", "select ", "password", "secret", "token"))


def test_only_a_restriction_is_temporary():
    temporary = {code for code in Code if not pc.PermissionRefusal(code).requires_operator}
    assert temporary == {Code.ACTIVE_RESTRICTION}


# ---------- differential against the whole-history evaluator ----------

def evaluation(p: nc.CapabilityPolicy, **over: object) -> nc.AuthorizationDecision:
    now = over.pop("now", NOW)
    base: dict[str, object] = dict(
        capability=p.capability, provider=p.provider, deployment=DeploymentIdentity(D1),
        policy_hash=nc.policy_hash(p), epochs=(1,), not_before=NOW - timedelta(minutes=1),
        expires_at=NOW + timedelta(minutes=59), revoked=False, restricted=False)
    endpoint = over.pop("endpoint", ENDPOINT)
    deployment = over.pop("expected", DeploymentIdentity(D1))
    base.update(over)
    req = nc.AuthorizationRequest(p.capability, nc.policy_hash(p), deployment, endpoint, now)  # type: ignore[arg-type]
    return nc.evaluate(p, req, nc.AuthorizationFacts(**base))  # type: ignore[arg-type]


def composed(p: nc.CapabilityPolicy, f: c.CriticalFacts, **req: object) -> Code | None:
    try:
        pc.check_capability_attempt(p, request(p.capability, **req), f)
    except pc.PermissionRefusal as exc:
        return exc.code
    return None


@pytest.mark.parametrize("cap", CAPS)
def test_the_two_contracts_agree_on_the_overlapping_conditions(cap):
    p = policy(cap)
    cases = [  # (label, composed code, evaluate code); None = allowed
        ("valid", composed(p, facts(p)), evaluation(p).code),
        ("wrong deployment", composed(p, facts(p), expected_deployment=DeploymentIdentity(D2)),
         evaluation(p, expected=DeploymentIdentity(D2)).code),
        ("revoked", composed(p, facts(p, revocation=c.StoredRevocation(cap.value, 1, "bob", "stop", NOW))),
         evaluation(p, revoked=True).code),
        ("expired", composed(p, facts(p, now=LATE)), evaluation(p, now=LATE).code),
        ("restricted", composed(p, facts(p, restricted=True)), evaluation(p, restricted=True).code),
        ("endpoint outside", composed(p, facts(p), endpoint="/v1/three"), evaluation(p, endpoint="/v1/three").code),
        ("wrong provider", composed(p, facts(p), provider="other"), evaluation(p, provider="other").code),
        ("policy mismatch", composed(policy(cap, endpoints=("/v1/one",)), facts(p)),
         evaluation(p, policy_hash="b" * 64).code),
    ]
    r = nc.RefusalCode
    mapping = {None: None, r.WRONG_DEPLOYMENT: Code.WRONG_DEPLOYMENT, r.REVOKED: Code.REVOKED, r.EXPIRED: Code.EXPIRED,
               r.ACTIVE_RESTRICTION: Code.ACTIVE_RESTRICTION, r.ENDPOINT_NOT_ALLOWED: Code.UNKNOWN_ENDPOINT,
               r.WRONG_PROVIDER: Code.WRONG_PROVIDER, r.POLICY_MISMATCH: Code.POLICY_MISMATCH}
    for label, ours, theirs in cases:
        assert ours == mapping[theirs], label


def test_missing_authorization_is_refused_by_both():
    p = policy()
    assert refusal(p, request(), facts(p, authorization=None)) is Code.MISSING_AUTHORIZATION
    ask = nc.AuthorizationRequest(p.capability, nc.policy_hash(p), DeploymentIdentity(D1), ENDPOINT, NOW)
    absent = nc.evaluate(p, ask, None)
    assert absent.code is nc.RefusalCode.MISSING_AUTHORIZATION


def test_the_documented_differences_are_real():
    p = policy()
    early = NOW - timedelta(minutes=2)
    assert evaluation(p, now=early).code is nc.RefusalCode.NOT_YET_VALID  # evaluate names it
    assert refusal(p, request(), facts(p, now=early)) is Code.MISSING_AUTHORIZATION  # the verifier calls it "none"
    both = dict(now=NOW + timedelta(days=1), revoked=True)  # precedence: both rank revocation first, then expiry
    assert evaluation(p, **both).code is nc.RefusalCode.REVOKED
    rev = c.StoredRevocation(p.capability.value, 1, "bob", "stop", NOW)
    assert refusal(p, request(), facts(p, now=NOW + timedelta(days=1), revocation=rev)) is Code.REVOKED
    # evaluate trusts the compiled hash it is given; only the highest-row path reads and verifies the stored bytes
    other = nc.policy_to_canonical(policy(hosts=("b.example.test",)))
    tampered = dataclasses.replace(facts(p).snapshot, canonical_policy=other)
    assert evaluation(p).allowed is True
    assert refusal(p, request(), facts(p, snapshot=tampered)) is Code.CORRUPT_FACTS


# ---------- purity of the module itself ----------

ALLOWED_IMPORTS = {"dataclasses", "datetime", "enum", "types",
                   "tradeplat.market_data.network_authorization_contract",
                   "tradeplat.market_data.network_capabilities"}


def test_the_module_is_pure_and_exposes_no_gate_or_permission_surface():
    tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported |= {a.name for a in node.names}
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0
            imported.add(node.module or "")
    assert imported <= ALLOWED_IMPORTS, imported - ALLOWED_IMPORTS
    calls = {n.func.id for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)}
    attrs = {n.func.attr for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)}
    attrs |= {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute) and n.attr in {"environ", "getenv"}}
    assert not calls & {"open", "print", "input", "exec", "eval", "__import__", "getattr", "setattr"}
    assert not attrs & {"now", "utcnow", "today", "time", "monotonic", "getenv", "environ", "urandom", "connect",
                        "execute", "begin", "random", "uuid4", "read_text", "write_text"}
    text = SOURCE.read_text(encoding="utf-8")
    for needle in ("sqlalchemy", "provider_gate", "provider_state", "provider_clearance", "os.environ", "socket",
                   "httpx", "urllib", "requests", "Transport", "Session", "marker", "execution", "trading"):
        assert needle not in text, needle
    public = {n for n in dir(pc) if not n.startswith("_")}
    assert not {n for n in public if any(w in n.lower() for w in ("gate", "grant", "token", "session", "connection",
                                                                  "engine", "transport", "factory", "marker"))}


def test_the_module_reads_no_clock_by_construction():
    # the only time in a result is the one the facts carry
    p = policy()
    result = pc.check_capability_attempt(p, request(), facts(p, now=NOW - timedelta(seconds=10)))
    assert result.observed_at == NOW - timedelta(seconds=10)


def test_the_permission_module_is_not_a_gate_and_only_the_capability_gate_imports_it():
    users = sorted(p.relative_to(ROOT).as_posix() for p in (ROOT / "tradeplat").rglob("*.py")
                   if p != SOURCE and "network_permission_contract" in p.read_text(encoding="utf-8"))
    assert users == ["tradeplat/market_data/network_request_gate.py"]  # C8e-5c-B: the capability gate, nothing else
