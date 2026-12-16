"""to_units refuses unsafe exponents (zeros included) before any power of ten (M5-G4-B-D3-C-C-B).

Dangerous probes run in one isolated, time-limited subprocess; RESOURCE_PROBE_EXPONENT=1001 is used by mutation runs so
a removed guard cannot try to build a billion-digit integer."""
import json
import os
import subprocess
import sys
import textwrap
from decimal import ROUND_UP, Decimal, localcontext
from pathlib import Path

import pytest

from tradeplat.paper.exact_units import ExactArithmeticError, to_units

D = Decimal
ROOT = Path(__file__).resolve().parents[1]
E = int(os.environ.get("RESOURCE_PROBE_EXPONENT", "999999999"))

PROBES = textwrap.dedent('''
    import json, sys
    sys.path.insert(0, ROOT)
    from datetime import datetime, UTC
    from decimal import Decimal as D
    from pathlib import Path
    from tests.test_paper_numeric import POL, _bar, _setup
    from tests.test_paper_regression import ENTRY_BAR
    from tradeplat.core.config import load_risk_config
    from tradeplat.paper.exact_units import to_units
    from tradeplat.paper.journal_replay import replay_journal
    from tradeplat.paper.ledger import Entry, Ledger, Line
    cfg = load_risk_config(Path(ROOT) / "config" / "risk.toml")
    out = {}

    def probe(name, fn):
        try:
            out[name] = ["ok", repr(fn())]
        except Exception as e:
            out[name] = [type(e).__name__, str(e)]
    for z in ("0E+%d" % E, "0E-%d" % E, "-0E+%d" % E):
        probe("to_units " + z, lambda z=z: to_units(D(z)))
        probe("post " + z, lambda z=z: Ledger().post(Entry("e", datetime.now(UTC), "m",
              (Line("CASH", debit=D(z) + 0 if False else D(z)), Line("X", credit=D(1))))))
    ex, _ = _setup(cfg)
    ex.on_bar(_bar(0, *ENTRY_BAR))
    es = list(ex.ledger.entries)
    ln = es[1].lines
    bad_line = Line(ln[0].account, debit=D("0E+%d" % E), credit=ln[0].credit)
    bad = Entry(es[1].entry_id, es[1].at, es[1].memo, (bad_line,) + ln[1:], es[1].meta)
    ex.ledger.entries[1] = bad
    probe("balance", lambda: ex.ledger.balance(ln[0].account))
    probe("replay", lambda: replay_journal([es[0], bad] + es[2:], POL, cfg.taker_fee_rate).problems)
    probe("reconcile", lambda: ex.reconcile())
    print(json.dumps(out))
''')


@pytest.fixture(scope="module")
def probes():
    r = subprocess.run([sys.executable, "-I", "-c", f"ROOT = {str(ROOT)!r}\nE = {E}\n" + PROBES],  # noqa: S603
                       capture_output=True, text=True, timeout=60, cwd=ROOT)
    assert r.returncode == 0, r.stderr[-1500:]
    return json.loads(r.stdout.strip().splitlines()[-1])


@pytest.mark.parametrize("text", ["0", "-0", "0E+5", "0E-5", "0.000", "0E+1000", "0E-1000", "-0E+1000"])
def test_zero_in_any_form_within_limits_is_integer_zero(text):
    assert to_units(D(text)) == 0


@pytest.mark.parametrize("text", ["0E+1001", "0E-1001", "-0E+1001", "1E+1001", "1E-1001", "NaN", "Infinity"])
def test_zero_and_nonzero_beyond_the_limits_are_a_fixed_refusal(text):
    with pytest.raises(ExactArithmeticError) as e:
        to_units(D(text))
    assert str(e.value) == "invalid amount"


@pytest.mark.parametrize("prec", [1, 3, 28, 80])
def test_ordinary_values_are_unchanged_in_any_context(prec):
    with localcontext() as ctx:
        ctx.prec, ctx.rounding = prec, ROUND_UP
        assert to_units(D("12345678901234567890.123456789012345678")) == 12345678901234567890123456789012345678
        assert to_units(D("-0.000000000000000001")) == -1
        assert to_units(D("1E+19")) == 10**37 and to_units(D("0E+1000")) == 0
    for bad in ("0.0000000000000000001", "1E+21", "1.5E-18"):
        with pytest.raises(ExactArithmeticError):
            to_units(D(bad))


def test_non_decimal_and_bool_and_float_are_refused():
    for bad in (0, 0.0, True, "0", None):
        with pytest.raises(ExactArithmeticError):
            to_units(bad)


def test_a_huge_zero_is_refused_fast_everywhere(probes):
    for k, (kind, text) in probes.items():
        if k.startswith(("to_units", "post")):
            assert kind in ("ExactArithmeticError", "LedgerError"), (k, kind)
            assert text == "invalid amount", (k, text)
            assert str(E) not in text
    assert probes["balance"][0] == "LedgerError" and probes["balance"][1] == "invalid amount"
    assert probes["replay"][0] == "ok" and probes["replay"][1] != "[]"  # a finding, not a hang
    assert probes["reconcile"][0] == "ok" and probes["reconcile"][1] != "[]"
    assert str(E) not in probes["replay"][1] + probes["reconcile"][1]
