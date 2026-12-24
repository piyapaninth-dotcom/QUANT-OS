"""M2-C8c: the pure network-capability contract. Offline; no database, clock, network or environment."""
import ast
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from tradeplat.market_data import network_capabilities as nc
from tradeplat.market_data.network_capabilities import (
    AuthorizationDecision,
    AuthorizationEpoch,
    AuthorizationFacts,
    AuthorizationRefusal,
    AuthorizationRequest,
    Capability,
    CapabilityPolicy,
    ContractError,
    DeploymentIdentity,
    Readiness,
    RefusalCode,
    StoreCondition,
    activation_readiness,
    evaluate,
    parse_capability,
    policy_from_canonical,
    policy_hash,
    policy_to_canonical,
    validate_policy,
)

NOW = datetime(2030, 1, 1, 12, 0, tzinfo=UTC)
DEP = DeploymentIdentity("123e4567-e89b-42d3-a456-426614174000")
OTHER_DEP = DeploymentIdentity("123e4567-e89b-42d3-a456-426614174001")


def policy(cap: Capability = Capability.BINANCE_REST_PUBLIC, **over: object) -> CapabilityPolicy:
    base: dict[str, object] = dict(
        schema_version=1, capability=cap, provider=nc.PROVIDER_OF[cap], protocol=nc.PROTOCOL_OF[cap],
        hosts=("a.example.test", "b.example.test"), endpoints=("/v1/one", "/v1/two"), budget_per_min=10,
        request_timeout_ms=2000, connect_timeout_ms=1000, max_body_bytes=5000, max_lifetime_s=3600)
    base.update(over)
    return CapabilityPolicy(**base)  # type: ignore[arg-type]


def facts(p: CapabilityPolicy | None = None, **over: object) -> AuthorizationFacts:
    p = p or policy()
    base: dict[str, object] = dict(
        capability=p.capability, provider=p.provider, deployment=DEP, policy_hash=policy_hash(p), epochs=(1, 2),
        not_before=NOW - timedelta(minutes=5), expires_at=NOW + timedelta(minutes=5), revoked=False, restricted=False)
    base.update(over)
    return AuthorizationFacts(**base)  # type: ignore[arg-type]


def request(p: CapabilityPolicy | None = None, **over: object) -> AuthorizationRequest:
    p = p or policy()
    base: dict[str, object] = dict(capability=p.capability, policy_hash=policy_hash(p), deployment=DEP,
                                   endpoint="/v1/one", now=NOW)
    base.update(over)
    return AuthorizationRequest(**base)  # type: ignore[arg-type]


def code_of(**over: object) -> RefusalCode | None:
    p = over.pop("p", None) or policy()  # type: ignore[assignment]
    f = over.pop("f", facts(p))
    cond = over.pop("cond", StoreCondition.OK)
    d = evaluate(p, request(p, **over), f, cond)  # type: ignore[arg-type]
    assert d.allowed is (d.code is None)
    return d.code


# --- identities ---

def test_exactly_three_capabilities_and_exact_parsing() -> None:
    assert {c.value for c in Capability} == {"binance_rest_public", "coingecko_rest_metadata", "binance_ws_notify"}
    for bad in ("BINANCE_REST_PUBLIC", " binance_rest_public", "binance", "*", "", None, 3, "binance_spot"):
        with pytest.raises(ContractError):
            parse_capability(bad)
    assert parse_capability("binance_ws_notify") is Capability.BINANCE_WS_NOTIFY


def test_provider_and_protocol_are_bound_to_the_capability() -> None:
    assert policy(Capability.BINANCE_WS_NOTIFY).protocol == "wss"
    for over in ({"provider": "coingecko"}, {"protocol": "wss"}, {"provider": "binance "}):
        with pytest.raises(ContractError):
            validate_policy(policy(**over))
    with pytest.raises(ContractError):
        validate_policy(policy(Capability.COINGECKO_REST_METADATA, provider="binance"))
    with pytest.raises(ContractError):
        validate_policy(policy(capability="binance_rest_public"))  # a plain string is not a Capability


# --- structure ---

@pytest.mark.parametrize("over", [
    {"schema_version": 2}, {"schema_version": True}, {"schema_version": 1.0},
    {"hosts": ("https://a.example.test",)}, {"hosts": ("A.example.test",)}, {"hosts": ("a.example.test:443",)},
    {"hosts": ("user@a.example.test",)}, {"hosts": ("a.example.test/x",)}, {"hosts": ("127.0.0.1",)},
    {"hosts": ("localhost",)}, {"hosts": ("b.example.test", "a.example.test")},
    {"hosts": ("a.example.test", "a.example.test")}, {"hosts": ["a.example.test"]}, {"hosts": ("é.example.test",)},
    {"endpoints": ("v1/one",)}, {"endpoints": ("/v1/one?x=1",)}, {"endpoints": ("/v1/../one",)},
    {"endpoints": ("/v1//one",)}, {"endpoints": ("/v1/two", "/v1/one")}, {"endpoints": ("/v1/one", "/v1/one")},
    {"endpoints": ("/" + "a" * 300,)}, {"endpoints": ("/",)},
    {"budget_per_min": 0}, {"budget_per_min": -1}, {"budget_per_min": True}, {"budget_per_min": 1.5},
    {"request_timeout_ms": 0}, {"connect_timeout_ms": -5}, {"max_body_bytes": 2**31},
    {"max_lifetime_s": float("nan")}, {"max_lifetime_s": float("inf")}, {"max_lifetime_s": "60"},
])
def test_invalid_policies_are_refused(over: dict[str, object]) -> None:
    with pytest.raises(ContractError):
        validate_policy(policy(**over))
    assert activation_readiness(policy(**over)) == (Readiness.INVALID_POLICY,)
    with pytest.raises(ContractError):
        policy_hash(policy(**over))


def test_websocket_subscription_form_and_bounds() -> None:
    validate_policy(policy(Capability.BINANCE_WS_NOTIFY, endpoints=("/ws/btcusdt@kline_1m",)))
    validate_policy(policy(budget_per_min=nc.MAX_INT))
    with pytest.raises(ContractError):
        validate_policy(policy(hosts=tuple(f"h{i:02d}.example.test" for i in range(17))))
    with pytest.raises(ContractError):
        validate_policy(policy(endpoints=tuple(f"/e{i:03d}" for i in range(65))))
    with pytest.raises(ContractError):
        validate_policy("not a policy")


def test_policy_is_immutable() -> None:
    p = policy()
    with pytest.raises(AttributeError):
        p.budget_per_min = 99  # type: ignore[misc]


# --- readiness ---

def test_complete_policy_is_ready() -> None:
    assert activation_readiness(policy()) == ()


def test_incomplete_but_valid_policy_hashes_and_is_not_ready() -> None:
    empty = policy(Capability.COINGECKO_REST_METADATA, hosts=(), endpoints=(), budget_per_min=None,
                   request_timeout_ms=None, connect_timeout_ms=None, max_body_bytes=None, max_lifetime_s=None)
    assert validate_policy(empty) is empty
    assert activation_readiness(empty) == (Readiness.NO_HOSTS, Readiness.NO_ENDPOINTS, Readiness.NO_BUDGET,
                                           Readiness.NO_TIMEOUT, Readiness.NO_BODY_CAP, Readiness.NO_LIFETIME)
    assert policy_hash(empty) == policy_hash(replace(empty))
    assert evaluate(empty, request(empty), facts(empty)).code is RefusalCode.POLICY_INCOMPLETE


@pytest.mark.parametrize(("over", "reason"), [
    ({"hosts": ()}, Readiness.NO_HOSTS), ({"endpoints": ()}, Readiness.NO_ENDPOINTS),
    ({"budget_per_min": None}, Readiness.NO_BUDGET), ({"request_timeout_ms": None}, Readiness.NO_TIMEOUT),
    ({"connect_timeout_ms": None}, Readiness.NO_TIMEOUT), ({"max_body_bytes": None}, Readiness.NO_BODY_CAP),
    ({"max_lifetime_s": None}, Readiness.NO_LIFETIME),
])
def test_each_missing_field_blocks_activation_alone(over: dict[str, object], reason: Readiness) -> None:
    assert activation_readiness(policy(**over)) == (reason,)
    assert evaluate(policy(**over), request(), facts()).allowed is False


# --- canonical form and hash ---

def test_canonical_bytes_are_fixed() -> None:
    p = policy(hosts=("a.example.test",), endpoints=("/v1/one",))
    assert policy_to_canonical(p) == (
        b'{"budget_per_min":10,"capability":"binance_rest_public","connect_timeout_ms":1000,'
        b'"endpoints":["/v1/one"],"hosts":["a.example.test"],"max_body_bytes":5000,"max_lifetime_s":3600,'
        b'"protocol":"https","provider":"binance","request_timeout_ms":2000,"schema_version":1}')
    assert policy_hash(p) == "e20bfbc9e099116c53bfb8d366677cb74e070dfbd5beb097f5ef7960fe9aa517"


def test_round_trip_and_stability() -> None:
    for cap in Capability:
        p = policy(cap)
        assert policy_from_canonical(policy_to_canonical(p)) == p
        assert policy_hash(p) == policy_hash(policy(cap))
    unset = policy(budget_per_min=None, max_lifetime_s=None, hosts=())
    assert policy_from_canonical(policy_to_canonical(unset)) == unset


@pytest.mark.parametrize(("field", "value"), [
    ("hosts", ("a.example.test",)), ("endpoints", ("/v1/one",)), ("budget_per_min", 11), ("request_timeout_ms", 2001),
    ("connect_timeout_ms", 1001), ("max_body_bytes", 5001), ("max_lifetime_s", 3601),
])
def test_every_safety_field_changes_the_hash(field: str, value: object) -> None:
    assert policy_hash(policy(**{field: value})) != policy_hash(policy())


def test_capability_provider_protocol_and_version_change_the_hash_or_are_invalid() -> None:
    hashes = {policy_hash(policy(c)) for c in Capability}
    assert len(hashes) == 3
    assert policy(Capability.BINANCE_REST_PUBLIC).provider == policy(Capability.BINANCE_WS_NOTIFY).provider
    assert policy_hash(policy(Capability.BINANCE_REST_PUBLIC)) != policy_hash(policy(Capability.BINANCE_WS_NOTIFY))
    for over in ({"schema_version": 2}, {"provider": "x"}, {"protocol": "http"}):
        with pytest.raises(ContractError):
            policy_hash(policy(**over))


def _canon(**over: object) -> dict[str, object]:
    return json.loads(policy_to_canonical(policy()).decode("ascii")) | over


def _dump(d: dict[str, object], **kw: object) -> bytes:
    return json.dumps(d, **kw).encode("utf-8")  # type: ignore[arg-type]


@pytest.mark.parametrize("data", [
    b"", b"[]", b"null", b"\xff\xfe", b"{", b"[" * 3000,
    b'{"a":1,"a":2}',
    _dump(_canon(), indent=1), _dump(_canon()),  # whitespace or key order is not canonical
    _dump(_canon(budget_per_min=10.0), sort_keys=True, separators=(",", ":")),
    _dump(_canon(budget_per_min=1e1), sort_keys=True, separators=(",", ":")),
    _dump(_canon(budget_per_min=True), sort_keys=True, separators=(",", ":")),
    _dump(_canon(budget_per_min=float("nan")), sort_keys=True, separators=(",", ":")),
    _dump(_canon(budget_per_min=float("inf")), sort_keys=True, separators=(",", ":")),
    _dump(_canon(schema_version=2), sort_keys=True, separators=(",", ":")),
    _dump(_canon(capability="other"), sort_keys=True, separators=(",", ":")),
    _dump(_canon(capability=["x"]), sort_keys=True, separators=(",", ":")),
    _dump(_canon(hosts="a.example.test"), sort_keys=True, separators=(",", ":")),
    _dump(_canon(extra=1), sort_keys=True, separators=(",", ":")),
    _dump({k: v for k, v in _canon().items() if k != "hosts"}, sort_keys=True, separators=(",", ":")),
    _dump(_canon(hosts=["b.example.test", "a.example.test"]), sort_keys=True, separators=(",", ":")),
    _dump(_canon(hosts=["é.example.test"]), sort_keys=True, separators=(",", ":"), ensure_ascii=False),
    b"x" * 5000,
])
def test_decoder_refuses_anything_not_canonical(data: bytes) -> None:
    with pytest.raises(ContractError):
        policy_from_canonical(data)


def test_decoder_refuses_non_bytes_and_noncanonical_numbers() -> None:
    with pytest.raises(ContractError):
        policy_from_canonical("{}")  # type: ignore[arg-type]
    good = policy_to_canonical(policy())
    with pytest.raises(ContractError):
        policy_from_canonical(good.replace(b'"budget_per_min":10', b'"budget_per_min":010'))
    with pytest.raises(ContractError):
        policy_from_canonical(good.replace(b'"budget_per_min":10', b'"budget_per_min":1e1'))


# --- identity, epoch, request types ---

def test_deployment_identity_rules() -> None:
    for bad in ("", "123E4567-E89B-42D3-A456-426614174000", "123e4567e89b42d3a456426614174000", "x" * 36,
                "00000000-0000-0000-0000-000000000000", None, 5):
        with pytest.raises(ContractError):
            DeploymentIdentity(bad)  # type: ignore[arg-type]
    assert DEP != OTHER_DEP


def test_epoch_rules() -> None:
    for bad in (0, -1, True, 1.0, "1", None):
        with pytest.raises(ContractError):
            AuthorizationEpoch(bad)  # type: ignore[arg-type]
    assert AuthorizationEpoch(1) < AuthorizationEpoch(2)
    assert nc.epochs_valid((1, 2, 5))  # gaps are allowed
    for bad in ((), (1, 1), (2, 1), (0, 1), (1, True), [1, 2], None):
        assert not nc.epochs_valid(bad)


def test_request_validation() -> None:
    p = policy()
    for over in ({"capability": "binance_rest_public"}, {"policy_hash": "abc"}, {"policy_hash": "A" * 64},
                 {"deployment": "x"}, {"endpoint": ""}, {"endpoint": "/" * 500}, {"now": datetime(2030, 1, 1)},
                 {"now": "2030-01-01"}):
        with pytest.raises(ContractError):
            request(p, **over)


# --- evaluation ---

def test_valid_facts_permit_one_request() -> None:
    d = evaluate(policy(), request(), facts())
    assert d.allowed is True
    assert (d.code, d.epoch, d.expires_at) == (None, 2, NOW + timedelta(minutes=5))
    assert d.require() is d


def test_a_valid_policy_alone_never_authorizes() -> None:
    assert code_of(f=None) is RefusalCode.MISSING_AUTHORIZATION
    assert evaluate(policy(), request(), None).allowed is False


def test_a_decision_has_no_truth_value() -> None:
    with pytest.raises(TypeError):
        bool(AuthorizationDecision(allowed=True))
    with pytest.raises(AuthorizationRefusal) as info:
        evaluate(policy(), request(), None).require()
    assert info.value.code is RefusalCode.MISSING_AUTHORIZATION
    assert str(info.value) == nc.REFUSAL_MESSAGES[RefusalCode.MISSING_AUTHORIZATION]


def test_identity_mismatches_refuse() -> None:
    p = policy()
    assert code_of(f=facts(p, capability=Capability.COINGECKO_REST_METADATA)) is RefusalCode.MISSING_AUTHORIZATION
    assert code_of(f=facts(p, provider="coingecko")) is RefusalCode.WRONG_PROVIDER
    assert code_of(f=facts(p, deployment=OTHER_DEP)) is RefusalCode.WRONG_DEPLOYMENT
    assert code_of(deployment=OTHER_DEP) is RefusalCode.WRONG_DEPLOYMENT
    assert code_of(f=facts(p, policy_hash="0" * 64)) is RefusalCode.POLICY_MISMATCH
    assert code_of(policy_hash="0" * 64) is RefusalCode.POLICY_MISMATCH
    assert code_of(capability=Capability.BINANCE_WS_NOTIFY) is RefusalCode.POLICY_MISMATCH


def test_one_capabilitys_authorization_never_serves_another() -> None:
    rest, ws = policy(Capability.BINANCE_REST_PUBLIC), policy(Capability.BINANCE_WS_NOTIFY)
    assert evaluate(ws, request(ws), facts(rest)).code is RefusalCode.MISSING_AUTHORIZATION
    assert evaluate(rest, request(ws), facts(rest)).code is RefusalCode.POLICY_MISMATCH


def test_endpoint_must_be_in_the_approved_set() -> None:
    assert code_of(endpoint="/v1/three") is RefusalCode.ENDPOINT_NOT_ALLOWED
    assert code_of(endpoint="/v1/one/") is RefusalCode.ENDPOINT_NOT_ALLOWED
    assert code_of(endpoint="/V1/ONE") is RefusalCode.ENDPOINT_NOT_ALLOWED
    assert code_of(endpoint="/v1/two") is None


def test_time_window_boundaries() -> None:
    p = policy()
    f = facts(p, not_before=NOW, expires_at=NOW + timedelta(seconds=10))
    assert evaluate(p, request(p, now=NOW), f).allowed is True  # at not_before: permitted
    assert evaluate(p, request(p, now=NOW - timedelta(microseconds=1)), f).code is RefusalCode.NOT_YET_VALID
    assert evaluate(p, request(p, now=NOW + timedelta(seconds=10)), f).code is RefusalCode.EXPIRED  # at expires_at
    assert evaluate(p, request(p, now=NOW + timedelta(seconds=10, microseconds=-1)), f).allowed is True


def test_revoked_and_restricted_refuse() -> None:
    assert code_of(f=facts(revoked=True)) is RefusalCode.REVOKED
    assert code_of(f=facts(restricted=True)) is RefusalCode.ACTIVE_RESTRICTION
    assert code_of(f=facts(revoked=True, restricted=True)) is RefusalCode.REVOKED
    assert code_of(f=facts(revoked=True, expires_at=NOW - timedelta(seconds=1))) is RefusalCode.REVOKED


@pytest.mark.parametrize("cond", [c for c in StoreCondition if c is not StoreCondition.OK])
def test_store_conditions_refuse_even_with_perfect_facts(cond: StoreCondition) -> None:
    expected = RefusalCode(cond.value)
    assert code_of(cond=cond) is expected
    assert evaluate(policy(), request(), None, cond).code is expected


def test_corrupt_or_contradictory_facts_refuse() -> None:
    p = policy()
    bad = [
        {"epochs": ()}, {"epochs": (1, 1)}, {"epochs": (3, 2)}, {"epochs": (0,)}, {"epochs": (True,)},
        {"epochs": [1, 2]}, {"expires_at": NOW - timedelta(hours=1), "not_before": NOW},
        {"expires_at": NOW - timedelta(minutes=5)}, {"not_before": datetime(2020, 1, 1)},
        {"expires_at": "tomorrow"}, {"revoked": None}, {"revoked": 1}, {"restricted": "no"},
        {"not_before": NOW - timedelta(days=2), "expires_at": NOW + timedelta(days=2)},  # longer than max_lifetime_s
    ]
    for over in bad:
        assert code_of(f=facts(p, **over)) is RefusalCode.CORRUPT_HISTORY, over
    assert code_of(f="facts") is RefusalCode.CORRUPT_HISTORY
    assert code_of(cond="OK") is RefusalCode.CORRUPT_HISTORY  # a look-alike string is not the condition


def test_unknown_inputs_refuse() -> None:
    assert evaluate(policy(), "request", facts()).code is RefusalCode.UNKNOWN_CAPABILITY  # type: ignore[arg-type]
    assert evaluate("policy", request(), facts()).code is RefusalCode.POLICY_INCOMPLETE  # type: ignore[arg-type]
    assert evaluate(policy(hosts=("BAD",)), request(), facts()).code is RefusalCode.POLICY_INCOMPLETE


def test_every_refusal_code_refuses_and_has_a_message() -> None:
    assert set(nc.REFUSAL_MESSAGES) == set(RefusalCode) and len(RefusalCode) == 16
    for code in RefusalCode:
        assert AuthorizationDecision(allowed=False, code=code).allowed is False
        assert str(AuthorizationRefusal(code)) == nc.REFUSAL_MESSAGES[code]
        assert not any(w in nc.REFUSAL_MESSAGES[code].lower() for w in ("password", "postgresql://", "token"))


def test_no_local_clock_fallback() -> None:
    p = policy()
    f = facts(p, not_before=datetime(2000, 1, 1, tzinfo=UTC), expires_at=datetime(2000, 1, 1, 0, 30, tzinfo=UTC))
    assert evaluate(p, request(p, now=datetime(2000, 1, 1, 0, 10, tzinfo=UTC)), f).allowed is True  # only `now` decides
    assert evaluate(p, request(p), f).code is RefusalCode.EXPIRED  # the real present is long after: no fallback


# --- source purity ---

SOURCE = Path(nc.__file__)
ALLOWED_IMPORTS = {"hashlib", "json", "re", "dataclasses", "datetime", "enum", "typing"}


def test_module_imports_only_pure_standard_library() -> None:
    tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported |= {a.name.split(".")[0] for a in node.names}
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0 and node.module is not None
            imported.add(node.module.split(".")[0])
    assert imported <= ALLOWED_IMPORTS, imported - ALLOWED_IMPORTS


def test_module_has_no_io_clock_randomness_or_environment() -> None:
    tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
    names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
    attrs = {n.func.attr for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)}
    attrs |= {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute) and n.attr in {"environ", "getenv"}}
    assert not names & {"hash", "open", "print", "input", "eval", "exec", "__import__"}
    assert not attrs & {"environ", "getenv", "now", "utcnow", "today", "time", "monotonic", "random", "uuid4",
                        "connect", "request", "get", "post", "read_text", "write_text"}


def test_only_the_pure_authorization_contract_uses_the_contract() -> None:
    root = SOURCE.parents[2]
    users = sorted(p.relative_to(root).as_posix() for p in (root / "tradeplat").rglob("*.py")
                   if p != SOURCE and "network_capabilities" in p.read_text(encoding="utf-8"))
    assert users == ["tradeplat/market_data/_network_repository_txn.py",  # C8e-4d-C: ContractError only
                     "tradeplat/market_data/network_authorization_contract.py",
                     "tradeplat/market_data/network_authorization_repository.py",  # C8e-4c: types and readiness only
                     "tradeplat/market_data/network_binance.py",  # D-038: the one compiled policy
                     "tradeplat/market_data/network_cli.py",  # D-038: the operator's on/off commands
                     "tradeplat/market_data/network_deployment_repository.py",  # MAX_INT and ContractError only
                     "tradeplat/market_data/network_factory.py",  # C8f-B-B: disabled foundation, validation only
                     "tradeplat/market_data/network_permission_contract.py",  # C8e-5b: pure composition
                     "tradeplat/market_data/network_request_gate.py"]  # C8e-5c-B: check path, no transport
