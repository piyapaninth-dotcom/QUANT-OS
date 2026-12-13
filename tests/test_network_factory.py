"""The disabled real-network factory foundation (M2-C8f-B-B): pure validation, one entry point that always refuses.
Offline only: nothing here opens a connection, reads the environment for a decision or needs PostgreSQL."""
import ast
import dataclasses
import inspect
import subprocess
import sys
from pathlib import Path

import httpx
import pytest

from tests.test_network_authorization_contract import D1, policy
from tradeplat.core.config import ROOT
from tradeplat.market_data import network_factory as nf
from tradeplat.market_data.network_capabilities import (
    Capability,
    ContractError,
    DeploymentIdentity,
    policy_hash,
)
from tradeplat.market_data.network_factory import (
    BudgetModel,
    FactoryConfig,
    PolicyBinding,
    RealNetworkRefused,
    RequestEvent,
    bind_policy,
    open_real_session,
    outcome_for,
)
from tradeplat.market_data.providers.base import GateOutcome, ProviderGateUnavailable
from tradeplat.market_data.providers.binance.adapter import make_transport
from tradeplat.market_data.providers.coingecko.transport import make_offline_transport

SOURCE = Path(nf.__file__)
CAPS = list(Capability)
HOST, PATHS = "a.example.test", ("/v1/one",)
ID = DeploymentIdentity(D1)


def config(cap: Capability = Capability.BINANCE_REST_PUBLIC, **over):
    base = dict(capability=cap, policy=policy(cap), expected_deployment=ID, host=HOST,
                budget_model=BudgetModel.REQUEST_COUNT)
    base.update(over)
    return FactoryConfig(**base)


def bound(cfg=None, hosts=(HOST,), endpoints=PATHS) -> PolicyBinding:
    return bind_policy(cfg or config(), hosts, endpoints)


# ---------- purity of the module ----------

def imported() -> set[str]:
    found: set[str] = set()
    for node in ast.walk(ast.parse(SOURCE.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            found.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            found.add(node.module)
    return found


def test_the_module_imports_only_the_pure_contracts_and_the_standard_library():
    assert imported() == {"collections.abc", "dataclasses", "enum", "typing",
                          "tradeplat.market_data.network_capabilities", "tradeplat.market_data.providers.base"}


def test_the_module_text_names_no_transport_database_environment_or_gate_machinery():
    tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
    for node in ast.walk(tree):  # the prose explains what is absent, so only CODE is scanned
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef)) and ast.get_docstring(node):
            node.body = node.body[1:] or [ast.Pass()]
    text = ast.unparse(tree).lower()
    for needle in ("ht" + "tpx", "sql" + "alchemy", "soc" + "ket", "req" + "uests", "url" + "lib", "os.en" + "viron",
                   "get" + "env", "psy" + "copg", "Capability" + "RequestGate", "network_request" + "_gate",
                   "Provider" + "StateRow", "Engine", "threading", "time.", "random", "uuid", "open("):
        assert needle.lower() not in text, needle


def test_importing_the_module_loads_no_http_or_database_library_and_opens_no_socket():
    code = (
        "import socket, sys\n"
        f"sys.path.insert(0, {str(ROOT)!r})\n"
        "def refuse(*a, **k):\n    raise SystemExit('network used')\n"
        "socket.socket.connect = refuse\nsocket.create_connection = refuse\nsocket.getaddrinfo = refuse\n"
        "import tradeplat.market_data.network_factory\n"
        "bad = sorted(m for m in ('httpx', 'sqlalchemy', 'psycopg', 'requests') if m in sys.modules)\n"
        "print(bad)\n")
    done = subprocess.run([sys.executable, "-I", "-c", code], cwd=ROOT, capture_output=True,  # noqa: S603
                          text=True, timeout=60, check=False)  # our own interpreter and fixed code
    assert done.returncode == 0 and done.stdout.strip() == "[]", (done.stdout, done.stderr[-400:])


def test_the_public_api_has_exactly_the_approved_names_and_no_enabling_parameter():
    public = {n for n, v in vars(nf).items() if not n.startswith("_") and getattr(v, "__module__", None) == nf.__name__}
    assert public == {"RealNetworkRefused", "BudgetModel", "FactoryConfig", "PolicyBinding", "bind_policy",
                      "open_real_session", "RequestEvent", "outcome_for"}
    banned = {"gate", "url", "base_url", "transport", "engine", "session", "enable", "enabled", "flag", "token",
              "credential", "api_key", "key", "secret", "env", "http_transport", "client"}
    for fn in (bind_policy, open_real_session, outcome_for):
        assert not banned & set(inspect.signature(fn).parameters), fn.__name__
    for cls in (FactoryConfig, PolicyBinding):
        assert not banned & {f.name for f in dataclasses.fields(cls)}, cls.__name__
    assert [f.name for f in dataclasses.fields(FactoryConfig)] == [
        "capability", "policy", "expected_deployment", "host", "budget_model"]


# ---------- the entry point always refuses ----------

def test_open_real_session_takes_nothing_and_always_refuses_with_one_fixed_text(monkeypatch):
    assert list(inspect.signature(open_real_session).parameters) == []
    for name in ("QUANT_REAL_NETWORK", "REAL_NETWORK", "ENABLE_REAL_NETWORK", "TRADEPLAT_NETWORK"):
        monkeypatch.setenv(name, "1")  # no environment value may change anything
    texts = set()
    for _ in range(3):
        with pytest.raises(RealNetworkRefused) as caught:
            open_real_session()
        assert caught.value.request_sent is False and caught.value.proven_unsent
        assert isinstance(caught.value, ProviderGateUnavailable)
        texts.add(str(caught.value))
    assert texts == {RealNetworkRefused.MESSAGE}
    for leak in ("http", "select", "postgres", "password", "/"):
        assert leak not in RealNetworkRefused.MESSAGE.lower()


def test_no_argument_can_be_passed_to_the_entry_point():
    for args, kwargs in (((True,), {}), ((), {"enabled": True}), ((), {"gate": object()}),
                         ((), {"url": "https://api.example.test"})):
        with pytest.raises(TypeError):
            open_real_session(*args, **kwargs)  # type: ignore[call-arg]


def test_a_complete_binding_does_not_enable_the_entry_point():
    binding = bound()
    assert binding.policy_hash
    with pytest.raises(RealNetworkRefused):
        open_real_session()
    assert not [n for n in dir(binding) if "authoriz" in n.lower() or "enabled" in n.lower() or "permit" in n.lower()]


def test_the_existing_transport_boundary_and_the_synthetic_coingecko_adapter_are_unchanged():
    with pytest.raises(ProviderGateUnavailable):
        make_transport(http_transport=httpx.HTTPTransport())
    with pytest.raises(ValueError):
        make_offline_transport("https://api.example.com", path="/synthetic/x", http_transport=httpx.MockTransport(
            lambda request: httpx.Response(200)))


# ---------- types ----------

def test_the_budget_model_has_exactly_two_members_and_no_default():
    assert [m.value for m in BudgetModel] == ["REQUEST_COUNT", "WEIGHTED_REQUEST"]
    with pytest.raises(TypeError):
        FactoryConfig(capability=Capability.BINANCE_REST_PUBLIC, policy=policy(), expected_deployment=ID,
                      host=HOST)  # type: ignore[call-arg]
    assert not hasattr(bind_policy, "__defaults__") or bind_policy.__defaults__ is None


@pytest.mark.parametrize("field, value", [
    ("capability", "binance_rest_public"), ("capability", None), ("policy", object()), ("policy", {"hosts": ()}),
    ("expected_deployment", D1), ("expected_deployment", None), ("host", None), ("host", b"a.example.test"),
    ("budget_model", "REQUEST_COUNT"), ("budget_model", True), ("budget_model", None)])
def test_a_config_with_a_value_of_the_wrong_type_is_refused(field, value):
    with pytest.raises(ContractError):
        config(**{field: value})


def test_values_are_immutable():
    cfg, binding = config(), bound()
    for obj, name, value in ((cfg, "host", "b.example.test"), (binding, "host", "b.example.test"),
                             (binding, "budget_per_min", 1)):
        with pytest.raises(dataclasses.FrozenInstanceError):
            setattr(obj, name, value)
    assert isinstance(binding.endpoints, tuple)


# ---------- the binding ----------

def test_a_consistent_configuration_copies_every_limit_exactly_and_derives_the_hash():
    cfg = config()
    binding = bind_policy(cfg, frozenset({HOST, "z.example.test"}), ["/v1/one"])
    p = cfg.policy
    assert binding == PolicyBinding(
        capability=Capability.BINANCE_REST_PUBLIC, policy_hash=policy_hash(p), host=HOST, endpoints=p.endpoints,
        budget_model=BudgetModel.REQUEST_COUNT, budget_per_min=p.budget_per_min,
        request_timeout_ms=p.request_timeout_ms, connect_timeout_ms=p.connect_timeout_ms,
        max_body_bytes=p.max_body_bytes, max_lifetime_s=p.max_lifetime_s)
    assert (binding.budget_per_min, binding.request_timeout_ms, binding.connect_timeout_ms, binding.max_body_bytes,
            binding.max_lifetime_s) == (10, 2000, 1000, 5000, 3600)  # the numbers of the test policy, nothing invented


def test_the_budget_model_is_kept_and_never_converted():
    for model in BudgetModel:
        got = bound(config(budget_model=model))
        assert got.budget_model is model and got.budget_per_min == 10  # the same count under either label


def test_the_policy_hash_is_stable_and_follows_the_policy():
    assert bound().policy_hash == bound().policy_hash == policy_hash(policy())
    other = policy(budget_per_min=11)
    assert bound(config(policy=other)).policy_hash == policy_hash(other) != bound().policy_hash


@pytest.mark.parametrize("cap", CAPS)
def test_each_capability_binds_only_its_own_policy(cap):
    own = bound(config(cap))
    assert own.capability is cap
    for other in CAPS:
        if other is not cap:
            with pytest.raises(ContractError):
                bind_policy(config(cap, policy=policy(other)), (HOST,), PATHS)  # another capability's policy


def test_a_policy_with_the_wrong_provider_or_protocol_is_refused():
    for over in ({"provider": "coingecko"}, {"protocol": "wss"}):
        with pytest.raises(ContractError):
            bound(config(policy=policy(**over)))


@pytest.mark.parametrize("over", [
    {"hosts": ()}, {"endpoints": ()}, {"budget_per_min": None}, {"request_timeout_ms": None},
    {"connect_timeout_ms": None}, {"max_body_bytes": None}, {"max_lifetime_s": None}])
def test_an_incomplete_policy_can_never_become_a_binding(over):
    with pytest.raises(ContractError):
        bound(config(policy=policy(**over)))


def test_host_and_endpoint_disagreements_are_refused_without_echoing_the_input():
    with pytest.raises(ContractError) as not_in_policy:
        bound(config(host="secret.example.test"), hosts=("secret.example.test",))
    with pytest.raises(ContractError):
        bound(hosts=("b.example.test",))  # not in the code allowlist
    for bad in (("/v1/one", "/v1/two"), ("/v1/two",), ()):
        with pytest.raises(ContractError):
            bound(endpoints=bad)
    assert "secret" not in str(not_in_policy.value)


@pytest.mark.parametrize("hosts, endpoints", [
    ("a.example.test", PATHS), ((HOST, HOST), PATHS), ((HOST, 1), PATHS), (None, PATHS),
    ((HOST,), "/v1/one"), ((HOST,), ("/v1/one", "/v1/one")), ((HOST,), (b"/v1/one",)), ((HOST,), None)])
def test_malformed_code_allowlists_are_refused(hosts, endpoints):
    with pytest.raises(ContractError):
        bind_policy(config(), hosts, endpoints)  # type: ignore[arg-type]


def test_a_non_config_is_refused():
    for bad in (None, object(), {"capability": Capability.BINANCE_REST_PUBLIC}):
        with pytest.raises(ContractError):
            bind_policy(bad, (HOST,), PATHS)  # type: ignore[arg-type]


def test_the_binding_is_pure_and_repeatable():
    cfg = config()
    first = bind_policy(cfg, (HOST,), PATHS)
    assert bind_policy(cfg, (HOST,), PATHS) == first and cfg == config()  # nothing is consumed or mutated


# ---------- the event table ----------

EXPECTED = {
    RequestEvent.VALID_RESPONSE: GateOutcome.SUCCESS,
    RequestEvent.HTTP_ERROR_RESPONSE: GateOutcome.FAILED,
    RequestEvent.RESTRICTION_RESPONSE: GateOutcome.FAILED,
    RequestEvent.INVALID_RESPONSE: GateOutcome.FAILED,
    RequestEvent.OVERSIZED_RESPONSE: GateOutcome.FAILED,
    RequestEvent.UNCERTAIN_TRANSPORT_FAILURE: GateOutcome.UNKNOWN,
    RequestEvent.UNCERTAIN_CANCELLATION: GateOutcome.UNKNOWN,
    RequestEvent.GATE_REFUSED_BEFORE_SEND: GateOutcome.FAILED,
    RequestEvent.UNKNOWN_AUTHORIZATION_COMMIT: None,
}


def test_the_event_table_is_exhaustive_and_exactly_the_approved_one():
    assert set(EXPECTED) == set(RequestEvent) and len(RequestEvent) == 9
    assert {event: outcome_for(event) for event in RequestEvent} == EXPECTED


def test_an_unknown_authorization_commit_is_terminal_and_never_a_normal_outcome():
    assert outcome_for(RequestEvent.UNKNOWN_AUTHORIZATION_COMMIT) is None
    assert all(outcome_for(e) is not None for e in RequestEvent if e is not RequestEvent.UNKNOWN_AUTHORIZATION_COMMIT)


def test_only_a_valid_response_succeeds_and_an_uncertain_send_is_never_failed_or_succeeded():
    assert [e for e in RequestEvent if outcome_for(e) is GateOutcome.SUCCESS] == [RequestEvent.VALID_RESPONSE]
    for event in (RequestEvent.UNCERTAIN_TRANSPORT_FAILURE, RequestEvent.UNCERTAIN_CANCELLATION):
        assert outcome_for(event) is GateOutcome.UNKNOWN
    for name in RequestEvent:  # a name states an observation, never that nothing (or something) was sent
        assert not {"UNSENT", "NOT_SENT", "DELIVERED", "NEVER"} & set(name.value.split("_"))


@pytest.mark.parametrize("bad", ["VALID_RESPONSE", None, 1, True, GateOutcome.SUCCESS, object()])
def test_an_invalid_event_is_refused_never_guessed(bad):
    with pytest.raises(ContractError):
        outcome_for(bad)  # type: ignore[arg-type]


# ---------- containment and immutability (pre-commit checks A and B) ----------

def test_every_malformed_input_to_bind_policy_ends_in_a_fixed_contract_error_never_a_raw_one():
    junk = [None, 1, 1.5, True, b"x", "x", object(), [], [[]], [{}], ({"a"},), (None,), (1,), ([HOST],), ((HOST,),)]
    for hosts in junk:
        for endpoints in junk:
            try:
                bind_policy(config(), hosts, endpoints)  # type: ignore[arg-type]
            except ContractError as caught:
                assert "object at 0x" not in str(caught)
            except Exception as other:  # noqa: BLE001  (the point of the test: nothing else may escape)
                pytest.fail(f"raw {type(other).__name__} for {hosts!r}, {endpoints!r}")
    for bad_config in (None, 1, "x", object(), config):
        with pytest.raises(ContractError):
            bind_policy(bad_config, (HOST,), PATHS)  # type: ignore[arg-type]


def test_a_generator_or_an_unhashable_entry_is_refused_cleanly():
    with pytest.raises(ContractError):
        bind_policy(config(), (h for h in (HOST,)), PATHS)  # type: ignore[arg-type]
    with pytest.raises(ContractError):
        bind_policy(config(), ([HOST],), PATHS)  # type: ignore[arg-type]


def test_an_invalid_event_cannot_be_coerced_into_a_valid_one():
    class Lookalike(str):
        def __eq__(self, other: object) -> bool:
            return True

        __hash__ = str.__hash__

    for bad in (Lookalike("VALID_RESPONSE"), "VALID_RESPONSE", RequestEvent.VALID_RESPONSE.value, 0):
        with pytest.raises(ContractError):
            outcome_for(bad)  # type: ignore[arg-type]


def test_a_caller_allowlist_changed_after_binding_changes_nothing():
    hosts, endpoints = [HOST], list(PATHS)
    binding = bind_policy(config(), hosts, endpoints)
    hosts.append("evil.example.test")
    endpoints.append("/v1/evil")
    hosts[0] = "other.example.test"
    assert binding.host == HOST and binding.endpoints == PATHS
    assert bind_policy(config(), (HOST,), PATHS) == binding


def test_the_binding_holds_no_mutable_container_and_cannot_be_changed():
    binding = bound()
    for value in dataclasses.asdict(binding).values():
        assert not isinstance(value, (list, set, dict, bytearray))
    assert binding.endpoints is config().policy.endpoints or binding.endpoints == PATHS
    for name in ("host", "endpoints", "budget_model", "policy_hash"):
        with pytest.raises(dataclasses.FrozenInstanceError):
            setattr(binding, name, getattr(binding, name))
    with pytest.raises((AttributeError, TypeError)):
        binding.endpoints.append("/x")  # type: ignore[attr-defined]


def test_no_binding_of_any_shape_changes_what_the_entry_point_does():
    for cap in CAPS:
        for model in BudgetModel:
            bound(config(cap, budget_model=model))
            with pytest.raises(RealNetworkRefused):
                open_real_session()
