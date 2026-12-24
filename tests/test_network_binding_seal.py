"""The private binding seal and the HTTP client's check of it (M2-C8f-C-B). The seal lifts nothing: every transport that
is not an httpx.MockTransport is still refused, with or without a seal. Offline only; no real transport is built."""
import ast
import dataclasses
import inspect
from pathlib import Path

import httpx
import pytest

from tests.test_network_authorization_contract import policy
from tests.test_network_factory import HOST, PATHS, config
from tests.test_network_request_gate import CAP, build
from tradeplat.core.config import ROOT
from tradeplat.market_data import _network_binding_seal as seal_mod
from tradeplat.market_data import network_request_gate as gate_mod
from tradeplat.market_data.network_capabilities import Capability, ContractError
from tradeplat.market_data.network_factory import BudgetModel, RealNetworkRefused, bind_policy, open_real_session
from tradeplat.market_data.network_request_gate import CapabilityRequestGate, _mint_binding_seal
from tradeplat.market_data.provider_gate import PostgresRequestGate
from tradeplat.market_data.providers.base import ProviderGateUnavailable
from tradeplat.market_data.providers.binance import adapter
from tradeplat.market_data.providers.http import HttpPolicy, Transport

DEADLINE = 30.0
HTTP = HttpPolicy(deadline_s=DEADLINE)
ENDPOINTS = {p: (lambda _q: 1) for p in PATHS}
MOCK = httpx.MockTransport(lambda request: httpx.Response(200, json={}))
BASE = f"https://{HOST}"


def binding(cap: Capability = CAP, **over):
    return bind_policy(config(cap, **over), (HOST,), PATHS)


def seal_for(gate=None, **over):
    gate = gate or build()
    return gate, _mint_binding_seal(gate, binding(), HTTP) if not over else dataclasses.replace(
        _mint_binding_seal(gate, binding(), HTTP), **over)


def make(seal, gate, base=BASE, endpoints=ENDPOINTS, policy_=HTTP, http=MOCK, allowed=frozenset({HOST})):
    return Transport(base, allowed_hosts=allowed, endpoints=endpoints, policy=policy_, http_transport=http, gate=gate,
                     _binding_seal=seal)  # type: ignore[arg-type]


def refused(**kw):
    with pytest.raises(ProviderGateUnavailable) as caught:
        make(**kw)
    assert caught.value.request_sent is False and caught.value.proven_unsent
    return str(caught.value)


# ---------- minting ----------

def test_an_exact_gate_with_a_matching_binding_and_deadline_mints_a_frozen_seal():
    gate, seal = seal_for()
    assert seal.capability == CAP.value == gate.capability and seal.policy_hash == gate.policy_hash
    assert seal.host == HOST and seal.endpoints == PATHS and seal.http_policy == HTTP and seal.gate is gate
    with pytest.raises(dataclasses.FrozenInstanceError):
        seal.host = "x"  # type: ignore[misc]
    assert not [f.name for f in dataclasses.fields(seal) if f.repr and f.name in {"gate", "seal"}]


def test_a_seal_cannot_be_built_directly_without_the_private_stamp():
    kw = dict(capability=CAP.value, policy_hash="h", host=HOST, endpoints=PATHS, http_policy=HTTP, gate=object())
    for stamp in (None, object(), True, "seal"):
        with pytest.raises(TypeError):
            seal_mod.CapabilityBindingSeal(seal=stamp, **kw)  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        seal_mod.CapabilityBindingSeal(**kw)  # type: ignore[call-arg]


def test_minting_refuses_every_gate_that_is_not_the_exact_class():
    class Sub(CapabilityRequestGate):
        pass

    class Structural:
        capability, policy_hash = CAP.value, binding().policy_hash

        def check(self, path): ...
        def record(self, *a): ...
        def finish(self, outcome): ...

    sub = Sub(build()._engine, CAP, policy(CAP), build()._expected, deadline_s=DEADLINE)
    for bad in (sub, Structural(), object(), None, PostgresRequestGate.__new__(PostgresRequestGate)):
        with pytest.raises(ContractError):
            _mint_binding_seal(bad, binding(), HTTP)


def test_minting_refuses_a_binding_for_another_capability_or_policy_and_another_deadline():
    gate = build()
    with pytest.raises(ContractError):
        _mint_binding_seal(gate, binding(Capability.COINGECKO_REST_METADATA), HTTP)
    other = bind_policy(config(policy=policy(budget_per_min=11)), (HOST,), PATHS)
    with pytest.raises(ContractError):
        _mint_binding_seal(gate, other, HTTP)
    for deadline in (DEADLINE + 1, DEADLINE - 1, 5.0):
        with pytest.raises(ContractError):
            _mint_binding_seal(gate, binding(), HttpPolicy(deadline_s=deadline))
    assert _mint_binding_seal(build(deadline_s=29.2), binding(), HttpPolicy(deadline_s=29.9))  # same ceiling, same TTL


# ---------- the client's check ----------

def test_the_gate_identity_accessors_are_read_only_and_do_no_io():
    gate = build()
    assert gate.capability == CAP.value and gate.policy_hash == binding().policy_hash
    for name in ("capability", "policy_hash"):
        assert isinstance(inspect.getattr_static(CapabilityRequestGate, name), property)
        with pytest.raises(AttributeError):
            setattr(gate, name, "x")


def test_a_matching_seal_with_a_mock_transport_builds_and_changes_nothing_else():
    gate, seal = seal_for()
    sealed = make(seal, gate)
    plain = Transport(BASE, allowed_hosts=frozenset({HOST}), endpoints=ENDPOINTS, policy=HTTP, http_transport=MOCK,
                      gate=gate)
    assert sealed.base_url == plain.base_url and sealed.policy == plain.policy
    sealed.close()
    plain.close()


@pytest.mark.parametrize("real", [lambda: httpx.HTTPTransport.__new__(httpx.HTTPTransport), lambda: object(),
                                  lambda: httpx.BaseTransport()])
def test_a_seal_never_admits_a_caller_supplied_real_transport(real):
    gate, seal = seal_for()
    assert "real-network transports are disabled" in refused(seal=seal, gate=gate, http=real())
    with pytest.raises(ProviderGateUnavailable):  # and without a seal the same refusal
        Transport(BASE, allowed_hosts=frozenset({HOST}), endpoints=ENDPOINTS, policy=HTTP, http_transport=real(),
                  gate=gate)


def test_only_a_matching_seal_lets_the_client_build_its_own_real_transport():
    gate, seal = seal_for()
    client = make(seal, gate, http=None)  # building sends nothing
    assert isinstance(client._client._transport, httpx.HTTPTransport)
    client.close()
    assert "disabled" in refused(seal=None, gate=gate, http=None)
    assert refused(seal=seal, gate=build(), http=None) == "the binding seal does not match this client"


def test_no_boolean_environment_or_caller_value_acts_as_a_seal(monkeypatch):
    gate, _ = seal_for()
    monkeypatch.setenv("QUANT_REAL_NETWORK", "1")
    for bad in (True, 1, "seal", object(), {"capability": CAP.value}, seal_mod):
        assert "does not match" in refused(seal=bad, gate=gate)


def test_a_structural_or_legacy_or_other_gate_is_refused_even_with_a_valid_seal():
    gate, seal = seal_for()

    class Fake:
        capability, policy_hash = gate.capability, gate.policy_hash

        def check(self, path): ...
        def record(self, *a): ...
        def finish(self, outcome): ...

    for bad in (Fake(), build(), PostgresRequestGate.__new__(PostgresRequestGate), None):
        assert "does not match" in refused(seal=seal, gate=bad)


@pytest.mark.parametrize("what, over", [
    ("host", {"base": "https://b.example.test", "allowed": frozenset({"b.example.test"})}),
    ("endpoint added", {"endpoints": {**ENDPOINTS, "/v1/two": lambda _q: 1}}),
    ("endpoint swapped", {"endpoints": {"/v1/two": lambda _q: 1}}),
    ("policy changed", {"policy_": HttpPolicy(deadline_s=DEADLINE, max_retries=1)}),
    ("policy missing", {"policy_": None})])
def test_a_seal_for_one_host_endpoint_set_or_policy_is_refused_for_another(what, over):
    gate, seal = seal_for()
    assert "does not match" in refused(seal=seal, gate=gate, **over), what


def test_a_seal_with_another_capability_or_hash_is_refused():
    gate, _ = seal_for()
    for over in ({"capability": Capability.BINANCE_WS_NOTIFY.value}, {"policy_hash": "0" * 64},
                 {"host": "z.example.test"}):
        _, seal = seal_for(gate, **over)
        assert "does not match" in refused(seal=seal, gate=gate)


def test_a_seal_for_one_gate_is_refused_for_an_equal_but_different_gate():
    gate, seal = seal_for()
    other = build()
    assert other.capability == gate.capability and other.policy_hash == gate.policy_hash
    assert "does not match" in refused(seal=seal, gate=other)


def test_error_text_is_fixed_and_leaks_nothing():
    gate, seal = seal_for()
    text = refused(seal=seal, gate=build(), base="https://b.example.test", allowed=frozenset({"b.example.test"}))
    assert text == "the binding seal does not match this client"


# ---------- public surfaces unchanged ----------

def test_the_public_constructor_and_make_transport_are_unchanged_and_the_parameter_is_private():
    params = inspect.signature(Transport.__init__).parameters
    assert params["_binding_seal"].kind is inspect.Parameter.KEYWORD_ONLY and params["_binding_seal"].default is None
    assert "_binding_seal" not in inspect.signature(adapter.make_transport).parameters
    with pytest.raises(ProviderGateUnavailable):
        adapter.make_transport(http_transport=httpx.HTTPTransport.__new__(httpx.HTTPTransport))


def test_the_factory_entry_point_still_refuses_after_a_seal_was_minted():
    seal_for()
    with pytest.raises(RealNetworkRefused):
        open_real_session()
    assert list(BudgetModel)  # the budget unit is still the owner's choice


def test_a_gate_refusal_such_as_an_unconfirmed_marker_ends_the_call_without_retry_or_backoff(monkeypatch):
    gate, seal = seal_for()
    client = make(seal, gate)
    monkeypatch.setattr(gate, "check", lambda path: (_ for _ in ()).throw(
        ProviderGateUnavailable("the marker could not be confirmed saved", request_sent=False)))
    calls = []
    monkeypatch.setattr(client, "_sleep", lambda s: calls.append(s))
    for _ in range(2):
        with pytest.raises(ProviderGateUnavailable) as caught:
            client.get_json(PATHS[0])
        assert caught.value.request_sent is False
    assert calls == []  # no retry, no backoff: a gate refusal ends the call at once
    client.close()


# ---------- source scans ----------

PROD = ROOT / "tradeplat"


def names(text: str) -> set[str]:
    return {n.id for n in ast.walk(ast.parse(text)) if isinstance(n, ast.Name)}


def test_only_the_gate_module_and_the_client_reference_the_seal():
    users = sorted(p.relative_to(ROOT).as_posix() for p in PROD.rglob("*.py")
                   if "_network_binding_seal" in p.read_text(encoding="utf-8") or "_binding_seal" in p.name)
    assert users == ["tradeplat/market_data/_network_binding_seal.py", "tradeplat/market_data/network_request_gate.py",
                     "tradeplat/market_data/providers/http.py"]
    for p in PROD.rglob("*.py"):
        if "_mint_binding_seal" in p.read_text(encoding="utf-8"):
            assert p.name in ("network_request_gate.py", "network_session.py"), p  # C8f-C-C-C-B: the one scoped session


def test_the_seal_module_imports_nothing_at_run_time_but_the_standard_library():
    tree = ast.parse(Path(seal_mod.__file__).read_text(encoding="utf-8"))
    runtime = set()
    for node in tree.body:
        if isinstance(node, ast.Import):
            runtime |= {a.name for a in node.names}
        elif isinstance(node, ast.ImportFrom):
            runtime.add(node.module or "")
    assert runtime == {"__future__", "dataclasses", "typing"}


def test_no_production_module_builds_a_real_http_transport_or_client_outside_the_one_client():
    for p in PROD.rglob("*.py"):
        text = p.read_text(encoding="utf-8")
        assert "HTTPTransport" not in text.replace("MockTransport", ""), p
        if p.name != "http.py":
            assert "httpx.Client(" not in text, p


def test_providers_import_no_database_and_the_gate_module_is_still_imported_by_no_production_module():
    for p in (PROD / "market_data" / "providers").rglob("*.py"):
        text = p.read_text(encoding="utf-8")
        assert "sqlalchemy" not in text and "network_request_gate" not in text, p
    importers = [p for p in PROD.rglob("*.py")
                 if p != Path(gate_mod.__file__) and "network_request_gate" in p.read_text("utf-8")]
    assert [p.name for p in importers] == ["network_session.py"]  # C8f-C-C-C-B: the one scoped session, nothing else


def test_this_file_does_not_sleep_or_touch_the_network():
    source = Path(__file__).read_text(encoding="utf-8")
    for needle in ("sle" + "ep(", "soc" + "ket", "req" + "uests", "url" + "lib"):
        assert needle not in source, needle


# ---------- pre-commit checks A, B, C ----------

def test_a_minted_seal_is_deeply_immutable_and_keeps_no_caller_container():
    gate = build()
    bind = binding()
    seal = _mint_binding_seal(gate, bind, HTTP)
    for name in ("capability", "policy_hash", "host", "endpoints", "http_policy", "gate", "seal"):
        with pytest.raises((dataclasses.FrozenInstanceError, AttributeError, TypeError)):
            setattr(seal, name, getattr(seal, name))
    assert isinstance(seal.endpoints, tuple) and all(isinstance(e, str) for e in seal.endpoints)
    with pytest.raises(dataclasses.FrozenInstanceError):
        seal.http_policy.deadline_s = 1.0  # type: ignore[misc]
    for value in (seal.capability, seal.policy_hash, seal.host):
        assert isinstance(value, str)
    assert not hasattr(seal, "__dict__")  # slots: no side dictionary to write into
    assert seal.gate is gate


def test_a_seal_with_a_mutable_policy_or_list_endpoints_cannot_even_be_built():
    @dataclasses.dataclass
    class Loose:
        deadline_s: float = 30.0

    kw = dict(capability=CAP.value, policy_hash="h", host=HOST, gate=object(), seal=seal_mod._SEAL)
    for bad_policy in (Loose(), Loose, object(), {"deadline_s": 30}, None):
        with pytest.raises(TypeError):
            seal_mod.CapabilityBindingSeal(endpoints=PATHS, http_policy=bad_policy, **kw)  # type: ignore[arg-type]
    for bad_endpoints in (list(PATHS), set(PATHS), "/v1/one", (1,)):
        with pytest.raises(TypeError):
            seal_mod.CapabilityBindingSeal(endpoints=bad_endpoints, http_policy=HTTP, **kw)  # type: ignore[arg-type]


def test_a_supplied_non_mock_transport_is_refused_whatever_the_seal():
    gate, good = seal_for()
    other_gate = build()

    class Angry:
        @property
        def capability(self):
            raise RuntimeError("boom")

        policy_hash = "x"

    for seal in (good, None, object(), True, "x", {}, good.__class__.__new__(good.__class__)):
        for g in (gate, other_gate, Angry(), None):
            for real in (httpx.HTTPTransport.__new__(httpx.HTTPTransport), object()):
                text = refused(seal=seal, gate=g, http=real)
                assert text == "real-network transports are disabled without the PostgreSQL gate"
            if seal is not good or g is not gate:
                refused(seal=seal, gate=g, http=None)


def test_a_malformed_seal_or_a_misbehaving_gate_gets_the_fixed_refusal_never_a_raw_error():
    gate, good = seal_for()

    class Angry:
        capability = CAP.value
        policy_hash = gate.policy_hash

        def __getattribute__(self, name):
            if name == "check":
                return object.__getattribute__(self, name)
            raise RuntimeError("boom")

    empty = good.__class__.__new__(good.__class__)  # no fields set at all
    for seal, g in ((empty, gate), (good, Angry()), (object(), Angry()), (good, object())):
        assert refused(seal=seal, gate=g) == "the binding seal does not match this client"


def test_no_production_code_mints_a_seal_and_minting_has_no_effect_on_the_gate():
    for p in PROD.rglob("*.py"):
        text = p.read_text(encoding="utf-8")
        calls = text.count("_mint_binding_seal(") - text.count("def _mint_binding_seal(")
        assert calls == (1 if p.name == "network_session.py" else 0), p  # C8f-C-C-C-B: exactly one call, in the session
    for p in (ROOT / "scripts").rglob("*.py"):
        assert "_mint_binding_seal" not in p.read_text(encoding="utf-8"), p
    gate = build()
    before = {k: v for k, v in vars(gate).items() if k != "_lock"}
    _mint_binding_seal(gate, binding(), HTTP)
    after = {k: v for k, v in vars(gate).items() if k != "_lock"}
    assert before == after and gate.ended is False and gate._epoch is None  # no marker, no session change
    body = inspect.getsource(_mint_binding_seal)
    for needle in ("short_txn", "db_now", "Session", "engine", "_engine", "check(", "record(", "finish("):
        assert needle not in body, needle


def test_a_look_alike_with_every_field_is_not_a_seal():
    from types import SimpleNamespace
    gate, good = seal_for()
    twin = SimpleNamespace(capability=good.capability, policy_hash=good.policy_hash, host=good.host,
                           endpoints=good.endpoints, http_policy=good.http_policy, gate=gate, seal=seal_mod._SEAL)
    assert refused(seal=twin, gate=gate) == "the binding seal does not match this client"
