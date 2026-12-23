"""Every Decimal-to-Fraction boundary refuses a huge exponent or coefficient before expanding it (M5-G4-B-D3-C-B2).

The dangerous probes run together in ONE isolated subprocess with a hard time limit, so a missing guard cannot hang
or exhaust the test run (the worst case is a timeout failure of this file only)."""
import json
import os
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
HUGE_EXPONENT = int(os.environ.get("RESOURCE_PROBE_EXPONENT", "999999999"))

PROBES = textwrap.dedent('''
    import json, sys
    sys.path.insert(0, ROOT)
    from decimal import Decimal as D
    from fractions import Fraction
    from tests.conftest import NOW, proposal_dict
    from tests.test_paper_numeric import POL, _bar, _setup
    from tests.test_paper_regression import ENTRY_BAR, STOP_GAP
    from tradeplat.core.config import load_risk_config
    from tradeplat.core.schemas import PortfolioSnapshot, Position
    import tradeplat.paper.exchange as exm
    from tradeplat.paper.fills import Bar, OrderType, Side, fill_price, floor_qty, floor_to_step
    from tradeplat.paper.numeric import exact
    from tradeplat.trading import rules, sizing
    cfg = load_risk_config(__import__("pathlib").Path(ROOT) / "config" / "risk.toml")
    E = int(__import__("os").environ.get("RESOURCE_PROBE_EXPONENT", "999999999"))  # mutation runs use 1001
    HUGE, TINY, LONG = D(f"1E+{E}"), D(f"1E-{E}"), D((0, (1,) * 1001, 0))
    out = {}

    def probe(name, fn):
        try:
            fn()
            out[name] = "NO ERROR"
        except Exception as e:
            out[name] = type(e).__name__ + ": " + str(e)

    def held():
        ex, _ = _setup(cfg)
        ex.on_bar(_bar(0, *ENTRY_BAR))
        return ex

    pf = PortfolioSnapshot(equity=D(10000), available_cash=D(10000), peak_equity=D(10000), realized_pnl_today=D(0),
                           realized_pnl_week=D(0), positions=[Position(symbol="BTCUSDT", notional=D(100))])
    for label, bad in (("huge", HUGE), ("tiny", TINY), ("long", LONG)):
        probe("numeric.exact " + label, lambda bad=bad: exact(bad))
        probe("policy.check_amount " + label, lambda bad=bad: POL.check_amount(bad, "x"))
        probe("policy.gross " + label, lambda bad=bad: POL.gross(Side.BUY, bad, D(1)))
        probe("rules.cash " + label, lambda bad=bad: rules.cash_violations(bad, D(1)))
        probe("rules.budget " + label, lambda bad=bad: rules.risk_budget(bad, cfg))
        probe("rules.exposure " + label, lambda bad=bad: rules.exposure_violations("X", bad, pf, cfg))
        probe("rules.stop " + label,
              lambda bad=bad: rules.stop_risk_violations(bad, D(1), D(1), D(1), D("0.001"), D(1)))
        probe("sizing.product " + label, lambda bad=bad: sizing.product(bad, D(1)))
        probe("exchange._fr " + label, lambda bad=bad: exm._fr(bad))
        bar = Bar("BTCUSDT", "1h", NOW, NOW, D(1), D(1), D(1), D(1), D(1), True)
        probe("fills.slippage " + label,
              lambda bad=bad, bar=bar: fill_price(Side.BUY, OrderType.MARKET, None, bar, bad))
        probe("fills.floor_qty " + label, lambda bad=bad: floor_qty(bad, D("0.001")))
        probe("fills.floor_step " + label, lambda bad=bad: floor_to_step(Fraction(1), bad))

    def tampered(field):
        ex = held()
        object.__setattr__(ex.fills[0], field, HUGE)
        return ex
    for field in ("qty", "price", "fee"):
        out["reconcile tampered " + field] = tampered(field).reconcile()
    ex = held()
    ex.positions["BTCUSDT"].qty = HUGE
    probe("snapshot huge position", lambda: ex.portfolio_snapshot({"BTCUSDT": D(1)}, NOW))
    ex = held()
    ex.positions["BTCUSDT"].qty = HUGE
    probe("bar loop huge position", lambda: ex.on_bar(_bar(1, *STOP_GAP)))
    ex = held()
    bad_bar = _bar(1, *STOP_GAP)
    probe("bar huge volume", lambda: ex.on_bar(Bar(bad_bar.symbol, bad_bar.timeframe, bad_bar.open_time,
                                                   bad_bar.close_time, bad_bar.open, bad_bar.high, bad_bar.low,
                                                   bad_bar.close, HUGE, True)))
    wide = Bar("BTCUSDT", "1h", NOW, NOW, HUGE, HUGE, HUGE, HUGE, D(1), True)
    probe("fills.price scaled huge", lambda: fill_price(Side.BUY, OrderType.MARKET, None, wide, D(5)))
    ex = held()
    probe("snapshot huge mark", lambda: ex.portfolio_snapshot({"BTCUSDT": HUGE}, NOW))
    ex = held()
    out["accepted exchange ok"] = held().reconcile()
    print(json.dumps(out))
''')


@pytest.fixture(scope="module")
def results():
    code = f"ROOT = {str(ROOT)!r}\n" + PROBES
    t0 = time.perf_counter()
    r = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, text=True,  # noqa: S603
                       timeout=60, cwd=ROOT)
    assert r.returncode == 0, r.stderr[-2000:]
    assert time.perf_counter() - t0 < 50
    return json.loads(r.stdout.strip().splitlines()[-1])


KINDS = ["huge", "tiny", "long"]
CLASSES = {"numeric": "NumericError", "policy": "NumericError", "rules": "ValueError", "sizing": "ValueError",
           "exchange": "ExactArithmeticError", "fills": "NumericError"}
FIXED = ("numeric operand outside the resource limits", "value is outside the resource limits", "invalid amount",
         "invalid numeric operand")


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("name", ["numeric.exact", "policy.check_amount", "policy.gross", "rules.cash", "rules.budget",
                                  "rules.exposure", "rules.stop", "sizing.product", "exchange._fr", "fills.slippage",
                                  "fills.floor_qty", "fills.floor_step"])
def test_every_boundary_refuses_an_unsafe_operand_with_fixed_text(results, name, kind):
    got = results[f"{name} {kind}"]
    assert got != "NO ERROR" and got.split(": ", 1)[0] == CLASSES[name.split(".")[0]], got  # each keeps its own class
    assert got.split(": ", 1)[1] in FIXED, got
    assert str(HUGE_EXPONENT) not in got and "1111" not in got  # no exponent, digits or value echoed


@pytest.mark.parametrize("field", ["qty", "price", "fee"])
def test_a_tampered_fill_is_a_fixed_finding_and_reconcile_does_not_hang(results, field):
    assert "fills: invalid_fill_values" in results[f"reconcile tampered {field}"]
    assert not any(str(HUGE_EXPONENT) in p for p in results[f"reconcile tampered {field}"])


def test_the_bar_loop_and_the_fill_price_refuse_unsafe_values(results):
    assert results["bar loop huge position"] == "ExactArithmeticError: invalid amount"
    assert results["fills.price scaled huge"] == "NumericError: value is outside the resource limits"
    # a bar with an unsafe volume never reaches the loop: bar validation refuses it first (BarError)
    assert results["bar huge volume"].startswith("BarError: ")


def test_the_exchange_refuses_unsafe_state_in_valuation(results):
    for name in ("snapshot huge position", "snapshot huge mark"):
        assert results[name].endswith("invalid amount"), results[name]


def test_an_ordinary_exchange_still_reconciles_clean(results):
    assert results["accepted exchange ok"] == []
