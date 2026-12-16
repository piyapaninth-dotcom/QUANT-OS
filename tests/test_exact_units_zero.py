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


# ---- closure (C-C-C): exact diagnostics, read-only reconcile, other ledger paths (exponent 1001 is refused fast) ----
import copy  # noqa: E402
from datetime import UTC, datetime  # noqa: E402

from tests.test_paper_numeric import _bar, _setup  # noqa: E402
from tests.test_paper_regression import ENTRY_BAR  # noqa: E402
from tradeplat.core.config import load_risk_config  # noqa: E402
from tradeplat.paper.ledger import Entry, Ledger, LedgerError, Line  # noqa: E402

BAD_ZERO = D("0E+1001")


def _corrupted():
    ex, _ = _setup(load_risk_config(ROOT / "config" / "risk.toml"))
    ex.on_bar(_bar(0, *ENTRY_BAR))
    e = ex.ledger.entries[1]
    first = Line(e.lines[0].account, debit=BAD_ZERO, credit=e.lines[0].credit)
    ex.ledger.entries[1] = Entry(e.entry_id, e.at, e.memo, (first, *e.lines[1:]), e.meta)
    return ex, e.lines[0].account


def test_reconcile_reports_exactly_the_fixed_findings_for_an_unsafe_zero_line():
    ex, account = _corrupted()
    assert ex.reconcile() == ["ledger: invalid_amount", "journal: amount_invalid@1", "journal: replay_incomplete",
                              "journal: comparison_skipped"]
    text = " ".join(ex.reconcile())
    assert "1001" not in text and account not in text and ex.ledger.entries[1].entry_id not in text


def test_reconcile_is_read_only_on_a_corrupted_journal():
    ex, _ = _corrupted()
    before = {k: copy.deepcopy(v) for k, v in vars(ex).items() if k != "ledger"}
    ledger_before = (copy.deepcopy(ex.ledger.entries), copy.deepcopy(ex.ledger._by_id))
    assert ex.reconcile() and ex.reconcile() == ex.reconcile()
    assert {k: v for k, v in vars(ex).items() if k != "ledger"} == before
    assert (ex.ledger.entries, ex.ledger._by_id) == ledger_before


def test_the_other_ledger_paths_refuse_an_unsafe_zero_with_the_fixed_ledger_error():
    ex, account = _corrupted()
    since = datetime(2000, 1, 1, tzinfo=UTC)
    assert ex.ledger.realized_net_since(since) is not None  # it only reads P&L and fee lines: the cash line is not one
    for call in (ex.ledger.is_balanced, lambda: ex.ledger.balance(account)):
        with pytest.raises(LedgerError) as e:
            call()
        assert str(e.value) == "invalid amount"
    led = Ledger()
    led.entries.append(Entry("f", since, "m", (Line("FEES", debit=BAD_ZERO), Line("CASH", credit=D(1)))))
    with pytest.raises(LedgerError, match="^invalid amount$"):
        led.realized_net_since(since)


def test_ordinary_zero_forms_in_a_ledger_still_behave_normally():
    led = Ledger()
    at = datetime(2020, 1, 1, tzinfo=UTC)
    lines = (Line("CASH", debit=D(5), credit=D("0E+3")), Line("CAPITAL", credit=D(5), debit=D("-0")))
    assert led.post(Entry("e1", at, "m", lines))
    assert led.balance("CASH") == 5 and led.is_balanced() and led.realized_net_since(at) == 0
