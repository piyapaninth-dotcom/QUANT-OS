"""The scoped session foundation (M2-C8f-C-C-C-B). Offline only: a fake PostgreSQL-dialect engine and an
httpx.MockTransport, no database, no network. The session has no request method in this slice, so none of these tests
can send anything."""
import ast
import logging
import math
import subprocess
import sys
import threading
from datetime import timedelta
from pathlib import Path

import httpx
import pytest

from tests.test_network_factory import HOST, PATHS, config
from tests.test_network_policy_repository import fake_pg_engine
from tests.test_network_request_gate import CAP
from tradeplat.core.config import ROOT
from tradeplat.market_data import network_session as ses
from tradeplat.market_data.network_capabilities import ContractError
from tradeplat.market_data.network_factory import BudgetModel, RealNetworkRefused, open_real_session
from tradeplat.market_data.network_request_gate import MARKER_MARGIN_S, GateFinishStatus
from tradeplat.market_data.network_session import NetworkSession, SessionConfigError, SessionRefused, _open_mock_session
from tradeplat.market_data.providers.base import GateOutcome
from tradeplat.market_data.providers.http import HttpPolicy

SOURCE = Path(ses.__file__)
PROD = ROOT / "tradeplat"
HTTP = HttpPolicy(connect_timeout_s=1.0, read_timeout_s=2.0, weight_budget_per_min=10, max_body_bytes=5000,
                  deadline_s=30.0)  # exactly the numbers of the test policy (budget 10, 2000 ms, 1000 ms, 5000 bytes)
MOCK = httpx.MockTransport(lambda request: httpx.Response(200, json={}))


def one(_q):
    return 1


def build(cfg=None, *, http=HTTP, endpoints=None, mock=MOCK, hosts=(HOST,), paths=PATHS, engine=None):
    return _open_mock_session(cfg or config(), engine or fake_pg_engine(), http_policy=http,
                              endpoints={p: one for p in PATHS} if endpoints is None else endpoints,
                              mock_transport=mock, code_hosts=hosts, code_endpoints=paths)


class Spy:
    """Records calls, can raise, and can run a hook inside the call."""

    def __init__(self, real, name, hook=None, raises=None):
        self.real, self.name, self.hook, self.raises, self.calls = real, name, hook, raises, []

    def __call__(self, *a):
        self.calls.append(a)
        if self.hook:
            self.hook()
        if self.raises:
            raise self.raises
        return self.real(*a)


def spy(session, **kw):
    gate_spy = Spy(session._gate.finish, "finish", kw.get("finish_hook"), kw.get("finish_raises"))
    close_spy = Spy(session._transport.close, "close", kw.get("close_hook"), kw.get("close_raises"))
    session._gate.finish, session._transport.close = gate_spy, close_spy
    return gate_spy, close_spy


# ---------- construction ----------

def test_a_session_cannot_be_built_directly():
    session = build()
    for stamp in (None, object(), True, "build", 0):
        with pytest.raises(TypeError):
            NetworkSession(stamp, session._gate, session._transport)
    with pytest.raises(TypeError):
        NetworkSession()  # type: ignore[call-arg]


def test_the_builder_makes_exactly_one_gate_one_seal_one_client_one_state_and_one_lock(monkeypatch):
    made = {"gate": 0, "seal": 0, "transport": 0}
    for name, key in (("CapabilityRequestGate", "gate"), ("_mint_binding_seal", "seal"), ("Transport", "transport")):
        real = getattr(ses, name)

        def counting(*a, _real=real, _key=key, **k):
            made[_key] += 1
            return _real(*a, **k)
        monkeypatch.setattr(ses, name, counting)
    session = build()
    assert made == {"gate": 1, "seal": 1, "transport": 1}
    assert session._state.phase.value == "NEW" and not session._state.busy and not session.terminated
    assert not session._lock.locked() and not session.cleanup_complete
    assert session.finish_status is GateFinishStatus.NOT_FINISHED


def test_the_client_and_gate_belong_to_the_session_and_are_bound_to_the_policy_host():
    session = build()
    assert session._transport._gate is session._gate
    assert session._transport.base_url == f"https://{HOST}"
    assert session._gate.capability == CAP.value and session._gate.ended is False


def test_the_gate_deadline_is_the_http_deadline_and_the_marker_lifetime_follows_it():
    for deadline in (12.5, 30.0, 59.0):
        http = HttpPolicy(connect_timeout_s=1.0, read_timeout_s=2.0, weight_budget_per_min=10, max_body_bytes=5000,
                          deadline_s=deadline)
        gate = build(http=http)._gate
        assert gate._ttl == timedelta(seconds=math.ceil(deadline) + MARKER_MARGIN_S)


def test_the_builder_has_no_default_http_policy_and_the_class_defaults_are_refused():
    with pytest.raises(TypeError):
        _open_mock_session(config(), fake_pg_engine(), endpoints={p: one for p in PATHS},  # type: ignore[call-arg]
                           mock_transport=MOCK, code_hosts=(HOST,), code_endpoints=PATHS)
    for bad in (HttpPolicy(), None, {}, "policy", object()):
        with pytest.raises(SessionConfigError):
            build(http=bad)


class Plain(httpx.BaseTransport):
    def handle_request(self, request):
        raise AssertionError("offline")


@pytest.mark.parametrize("transport", [None, Plain(), lambda r: httpx.Response(200), "mock", object(), httpx.Client])
def test_only_an_offline_mock_transport_is_accepted(transport):
    with pytest.raises(SessionConfigError, match="only an offline mock transport"):
        build(mock=transport)


@pytest.mark.parametrize("kwargs", [
    {"http": HttpPolicy(connect_timeout_s=1.0, read_timeout_s=2.0, weight_budget_per_min=11, max_body_bytes=5000)},
    {"http": HttpPolicy(connect_timeout_s=1.5, read_timeout_s=2.0, weight_budget_per_min=10, max_body_bytes=5000)},
    {"http": HttpPolicy(connect_timeout_s=1.0, read_timeout_s=2.5, weight_budget_per_min=10, max_body_bytes=5000)},
    {"http": HttpPolicy(connect_timeout_s=1.0, read_timeout_s=2.0, weight_budget_per_min=10, max_body_bytes=5001)},
    {"endpoints": {}}, {"endpoints": {"/v1/other": one}}, {"endpoints": {PATHS[0]: one, "/v1/two": one}},
    {"endpoints": {PATHS[0]: "not a function"}}, {"endpoints": [PATHS[0]]}, {"endpoints": 5},
], ids=["budget", "connect", "read", "body", "none", "other", "extra", "not-callable", "list", "number"])
def test_every_disagreement_is_refused_before_a_gate_exists(monkeypatch, kwargs):
    monkeypatch.setattr(ses, "CapabilityRequestGate", lambda *a, **k: pytest.fail("a gate was built"))
    with pytest.raises(SessionConfigError):
        build(**kwargs)


@pytest.mark.parametrize("kwargs", [
    {"hosts": ("other.example.test",)}, {"hosts": ()}, {"paths": ("/v1/other",)}, {"paths": ("/v1/one", "/v1/two")},
    {"cfg": config(host="other.example.test")},
], ids=["host-not-in-code", "no-host", "path", "extra-path", "host-not-in-policy"])
def test_host_and_endpoint_disagreement_with_the_policy_is_refused_before_a_gate_exists(monkeypatch, kwargs):
    monkeypatch.setattr(ses, "CapabilityRequestGate", lambda *a, **k: pytest.fail("a gate was built"))
    with pytest.raises(ContractError):
        build(**kwargs)


def test_a_wrong_engine_or_config_is_refused_by_the_gate_and_the_binding():
    with pytest.raises(Exception, match="engine"):
        build(engine=object())
    with pytest.raises(ContractError):
        _open_mock_session(object(), fake_pg_engine(), http_policy=HTTP,  # type: ignore[arg-type]
                           endpoints={PATHS[0]: one}, mock_transport=MOCK, code_hosts=(HOST,), code_endpoints=PATHS)


def test_a_request_count_budget_uses_the_constant_one_and_never_runs_a_caller_function():
    calls = []

    def never(_q):
        calls.append(1)
        raise RuntimeError("must not run")
    session = build(endpoints={PATHS[0]: never})
    assert calls == [] and all(f is ses._one for f in session._transport._endpoints.values())
    assert session._transport._endpoints[PATHS[0]]({"any": "query"}) == 1


def test_the_client_is_built_with_the_bound_host_only_and_the_seal_minted_for_this_gate(monkeypatch):
    seen = {}
    real = ses.Transport

    def capture(*a, **k):
        seen.update(k, base=a[0])
        return real(*a, **k)
    monkeypatch.setattr(ses, "Transport", capture)
    session = build()
    assert seen["allowed_hosts"] == frozenset({HOST}) and seen["base"] == f"https://{HOST}"
    seal = seen["_binding_seal"]
    assert seal is not None and seal.gate is session._gate and seal.host == HOST and seal.http_policy == HTTP
    assert seen["gate"] is session._gate and seen["policy"] == HTTP
    assert isinstance(seen["http_transport"], httpx.MockTransport)


def test_a_weighted_budget_refuses_a_weight_that_is_not_a_function():
    with pytest.raises(SessionConfigError, match="must be a function"):
        build(config(budget_model=BudgetModel.WEIGHTED_REQUEST), endpoints={PATHS[0]: 3})


def test_a_base_exception_from_the_cleanup_leaves_the_context_manager_and_is_not_swallowed():
    session = build()
    gate_spy, _ = spy(session, close_raises=KeyboardInterrupt())
    with pytest.raises(KeyboardInterrupt):
        with session:
            pass
    assert len(gate_spy.calls) == 1 and session.cleanup_complete


def test_a_weighted_budget_uses_the_explicit_caller_weights_but_only_valid_ones_ever_reach_the_client():
    calls = []

    def heavy(q):
        calls.append(dict(q))
        return 3
    session = build(config(budget_model=BudgetModel.WEIGHTED_REQUEST), endpoints={PATHS[0]: heavy})
    assert calls == []  # a caller function is never run while the session is built
    assert session._transport._endpoints[PATHS[0]]({"a": "b"}) == 3 and calls == [{"a": "b"}]
    for bad in (True, False, 0, -1, 1.0, 1.5, "3", None, 2**70 + 0.5):
        weigh = build(config(budget_model=BudgetModel.WEIGHTED_REQUEST),
                      endpoints={PATHS[0]: lambda q, v=bad: v})._transport._endpoints[PATHS[0]]
        with pytest.raises(ValueError, match="positive whole number"):
            weigh({})
    with pytest.raises(ZeroDivisionError):  # the caller's own error is not hidden or converted
        build(config(budget_model=BudgetModel.WEIGHTED_REQUEST),
              endpoints={PATHS[0]: lambda q: 1 // 0})._transport._endpoints[PATHS[0]]({})


def test_the_agreement_error_text_is_fixed_and_leaks_nothing():
    secret = "SECRET-TOKEN-123"
    http = HttpPolicy(connect_timeout_s=1.0, read_timeout_s=2.0, weight_budget_per_min=10, max_body_bytes=5001)
    with pytest.raises(SessionConfigError) as caught:
        build(http=http, endpoints={PATHS[0]: one})
    assert str(caught.value) == "the body-size limit differs from the compiled policy"
    assert secret not in str(caught.value)


# ---------- the public surface ----------

def test_the_session_exposes_only_get_json_close_the_context_manager_and_three_read_only_properties():
    session = build()
    public = {n for n in dir(session) if not n.startswith("_")}
    assert public == {"get_json", "close", "terminated", "cleanup_complete", "finish_status"}
    for name in ("terminated", "cleanup_complete", "finish_status"):
        with pytest.raises(AttributeError):
            setattr(session, name, True)
    with pytest.raises(AttributeError):
        session.extra = 1  # type: ignore[attr-defined]  # slots: nothing can be attached


def test_nothing_public_leads_to_the_gate_the_client_the_engine_or_the_seal():
    session = build()
    forbidden = {id(session._gate), id(session._transport)}
    for name in (n for n in dir(session) if not n.startswith("_")):
        value = getattr(session, name)
        assert id(value) not in forbidden and not hasattr(value, "_gate")
    assert "gate" not in repr(session).lower() and HOST not in repr(session)


def test_the_real_network_factory_is_still_disabled_and_a_session_changes_nothing_about_it():
    build()
    with pytest.raises(RealNetworkRefused):
        open_real_session()


# ---------- cleanup ----------

def test_an_unused_session_closes_with_unknown_and_the_gate_reports_not_held():
    session = build()
    gate_spy, close_spy = spy(session)
    session.close()
    assert gate_spy.calls == [(GateOutcome.UNKNOWN,)] and len(close_spy.calls) == 1
    assert session.terminated and session.cleanup_complete
    assert session.finish_status is GateFinishStatus.NOT_HELD


def test_close_runs_the_cleanup_exactly_once_and_repeated_close_is_safe():
    session = build()
    gate_spy, close_spy = spy(session)
    for _ in range(4):
        session.close()
    assert len(gate_spy.calls) == 1 and len(close_spy.calls) == 1
    assert session.finish_status is GateFinishStatus.NOT_HELD


def test_the_client_is_closed_before_the_gate_finishes():
    session = build()
    order = []
    spy(session, close_hook=lambda: order.append("client"), finish_hook=lambda: order.append("gate"))
    session.close()
    assert order == ["client", "gate"]


def test_the_state_lock_is_not_held_while_the_cleanup_runs_and_the_flags_are_set_afterwards():
    session = build()
    seen = {}

    def inside():
        seen["locked"] = session._lock.locked()
        seen["terminated"], seen["complete"] = session.terminated, session.cleanup_complete
    spy(session, close_hook=inside)
    session.close()
    assert seen == {"locked": False, "terminated": True, "complete": False}  # ended is not the same as cleaned up
    assert session.cleanup_complete and not session._lock.locked()


def test_a_client_close_failure_is_logged_by_class_only_and_does_not_stop_the_finish(caplog):
    session = build()
    gate_spy, _ = spy(session, close_raises=RuntimeError("https://secret.example.test/?key=SECRET"))
    with caplog.at_level(logging.WARNING):
        session.close()  # no exception reaches the caller
    assert len(gate_spy.calls) == 1 and session.cleanup_complete
    assert "RuntimeError" in caplog.text and "SECRET" not in caplog.text and "secret.example" not in caplog.text
    assert session.finish_status is GateFinishStatus.NOT_HELD


@pytest.mark.parametrize("exc", [KeyboardInterrupt, SystemExit, GeneratorExit])
def test_a_base_exception_from_the_client_close_still_finishes_and_is_not_swallowed(exc):
    session = build()
    gate_spy, _ = spy(session, close_raises=exc())
    with pytest.raises(exc):
        session.close()
    assert len(gate_spy.calls) == 1 and session.cleanup_complete and session.terminated
    assert session.finish_status is GateFinishStatus.NOT_HELD
    session.close()  # a second close claims nothing and raises nothing
    assert len(gate_spy.calls) == 1


def test_a_base_exception_from_the_finish_still_publishes_the_status_and_propagates():
    session = build()
    spy(session, finish_raises=KeyboardInterrupt())
    with pytest.raises(KeyboardInterrupt):
        session.close()
    assert session.cleanup_complete and session.terminated
    assert session.finish_status is GateFinishStatus.NOT_FINISHED  # the gate never ran: the status says so


def test_the_published_status_comes_only_from_the_gate_and_is_never_a_release_here():
    kept = build()
    kept._gate._epoch = 7  # a marker was taken: an unused-outcome UNKNOWN keeps it until it expires
    kept.close()
    assert kept.finish_status is GateFinishStatus.KEPT_UNKNOWN
    broken = build()
    broken._gate._epoch, broken._gate._broken = 7, True
    broken.close()
    assert broken.finish_status is GateFinishStatus.SKIPPED_BROKEN
    for session in (build(), kept, broken):
        assert session.finish_status is not GateFinishStatus.RELEASED


def test_an_exception_from_the_finish_publishes_what_the_gate_reports_and_is_never_retried(caplog):
    session = build()
    gate_spy, _ = spy(session, finish_raises=RuntimeError("SECRET-in-message"))
    with pytest.raises(RuntimeError):
        session.close()
    assert session.cleanup_complete and session.finish_status is GateFinishStatus.NOT_FINISHED
    session.close()
    assert len(gate_spy.calls) == 1 and "SECRET" not in caplog.text


def test_a_cleanup_failure_never_reopens_the_session():
    session = build()
    spy(session, close_raises=KeyboardInterrupt())
    with pytest.raises(KeyboardInterrupt):
        session.close()
    assert session._state.phase.value == "CLOSED" and session.terminated
    with pytest.raises(SessionRefused):
        session.__enter__()


def test_a_close_from_another_thread_while_the_cleanup_runs_returns_at_once_and_claims_nothing():
    session = build()
    entered, release = threading.Event(), threading.Event()

    def block():
        entered.set()
        assert release.wait(10)
    gate_spy, close_spy = spy(session, close_hook=block)
    first = threading.Thread(target=session.close)
    first.start()
    assert entered.wait(10)
    session.close()  # returns without waiting: another thread owns the cleanup
    assert not session.cleanup_complete and len(gate_spy.calls) == 0
    release.set()
    first.join(10)
    assert not first.is_alive() and session.cleanup_complete
    assert len(gate_spy.calls) == 1 and len(close_spy.calls) == 1


def test_many_threads_closing_at_once_run_the_cleanup_exactly_once():
    session = build()
    gate_spy, close_spy = spy(session)
    barrier = threading.Barrier(8)

    def work():
        barrier.wait(10)
        session.close()
    threads = [threading.Thread(target=work) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    assert len(gate_spy.calls) == 1 and len(close_spy.calls) == 1 and session.cleanup_complete


# ---------- context manager ----------

def test_the_context_manager_returns_the_session_holds_nothing_and_closes_on_exit():
    session = build()
    gate_spy, _ = spy(session)
    with session as entered:
        assert entered is session and not session.terminated and gate_spy.calls == [] and session._gate._epoch is None
    assert session.terminated and session.cleanup_complete and len(gate_spy.calls) == 1


def test_the_context_manager_swallows_nothing_and_exit_returns_none():
    session = build()
    gate_spy, _ = spy(session)
    for exc in (RuntimeError, KeyboardInterrupt, SystemExit):
        fresh = build()
        fresh_gate_spy, _ = spy(fresh)
        with pytest.raises(exc):
            with fresh:
                raise exc("x")
        assert fresh.cleanup_complete and len(fresh_gate_spy.calls) == 1
    assert session.__exit__(None, None, None) is None
    assert session.__exit__(RuntimeError, RuntimeError("x"), None) is None and len(gate_spy.calls) == 1


def test_entering_a_closed_session_is_refused_with_a_fixed_text_that_proves_nothing_was_sent():
    session = build()
    session.close()
    with pytest.raises(SessionRefused) as caught:
        with session:
            pytest.fail("entered")
    assert str(caught.value) == "the session is closed or broken"
    assert caught.value.request_sent is False and caught.value.proven_unsent


def test_repeated_exit_and_close_after_exit_are_safe():
    session = build()
    gate_spy, _ = spy(session)
    with session:
        pass
    session.close()
    session.__exit__(None, None, None)
    assert len(gate_spy.calls) == 1


# ---------- source scans ----------

def code_of(path: Path) -> str:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef)) and ast.get_docstring(node):
            node.body = node.body[1:] or [ast.Pass()]
    return ast.unparse(tree)


def test_no_production_module_imports_the_session_or_calls_the_builder():
    for p in PROD.rglob("*.py"):
        if p == SOURCE or p.name == "network_binance.py":  # D-038: the one caller of the sealed builder
            continue
        text = p.read_text(encoding="utf-8")
        if p.name == "live.py":  # D-040: it names the permit's type, nothing else from that module
            text = text.replace("from tradeplat.market_data.network_session import StreamPermit\n", "")
        assert "network_session" not in text.replace("network_session_state", ""), p
        assert "_open_mock_session" not in text, p
    for p in (ROOT / "scripts").rglob("*.py"):
        assert "network_session" not in p.read_text(encoding="utf-8"), p


def test_the_session_module_imports_no_database_library_at_run_time_and_builds_no_real_transport():
    tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
    runtime = set()
    for node in tree.body:
        if isinstance(node, ast.Import):
            runtime |= {a.name for a in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module:
            runtime.add(node.module)
    assert not {m for m in runtime if m.startswith(("sqlalchemy", "psycopg", "requests", "urllib", "socket"))}
    code = code_of(SOURCE)
    for needle in ("HTTP" + "Transport", "httpx.Client", "environ", "getenv", "sle" + "ep(", "datetime.now",
                   "open(", "network_capabilities", "network_permission_contract",
                   "network_authorization_contract", "provider_state", "_network_binding_seal"):
        assert needle not in code, needle


def test_the_session_lock_is_only_taken_around_pure_transitions_and_status_writes():
    code = code_of(SOURCE)
    # three properties, close, enter, status publication, request admission, request completion
    assert code.count("with self._lock:") == 8
    for call in ("self._transport.close()", "self._transport.get_json(", "self._gate.finish(", "self._gate.ended",
                 "log.warning(", "self._cleanup("):
        for block in code.split("with self._lock:")[1:]:
            head = block.split("\n")[1:3]  # the line(s) directly under the lock
            assert not any(call in line for line in head), call


def test_importing_the_session_opens_no_socket():
    code = (f"import sys\nsys.path.insert(0, {str(ROOT)!r})\nimport socket\n"
            "def refuse(*a, **k):\n    raise SystemExit('network used')\n"
            "socket.socket.connect = refuse\nsocket.getaddrinfo = refuse\n"
            "import tradeplat.market_data.network_session\n")
    done = subprocess.run([sys.executable, "-I", "-c", code], cwd=ROOT, capture_output=True,  # noqa: S603
                          text=True, timeout=60, check=False)
    assert done.returncode == 0, done.stderr[-300:]


def test_this_file_does_not_sleep_or_touch_the_network():
    source = Path(__file__).read_text(encoding="utf-8")
    for needle in ("sle" + "ep(", "soc" + "ket.create_connection", "req" + "uests.", "url" + "lib.request"):
        assert needle not in source, needle
