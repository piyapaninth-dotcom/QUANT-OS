"""Missing-bar diagnostics (M5-G2-D-B): observation only, committed with the revealing bar."""
import hashlib
import json
from dataclasses import FrozenInstanceError, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D

import pytest

import tradeplat.paper.exchange as mod
from tests.conftest import NOW
from tests.test_paper_bar_integration import PLUS7, everything, shifted
from tests.test_paper_numeric import _bar, _setup
from tests.test_paper_regression import ENTRY_BAR, _FailingMarks
from tradeplat.paper.bars import BarConflictError, BarOrderError
from tradeplat.paper.fills import Bar
from tradeplat.paper.gaps import detect_gap, gap_id
from tradeplat.paper.numeric import NumericError

H = timedelta(hours=1)
QUIET = ("100800", "101000", "100000", "100800")  # a bar that fills nothing


def gaps(ex):
    return [(g.first_missing_open, g.missing_intervals, g.aligned_to_stream, g.revealed_by_bar_key)
            for g in ex.bar_gaps]


def hand_id(symbol, tf, first_missing):
    d = {"v": 1, "kind": "bar_gap", "symbol": symbol, "timeframe": tf, "first_missing_open": first_missing}
    return hashlib.sha256(json.dumps(d, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


# ---- pure detection ----------------------------------------------------------------------------------------------
def test_detect_gap_counts_missing_openings_with_exact_integer_arithmetic():
    t = datetime(2026, 1, 1, 10, tzinfo=UTC)
    ms = 3_600_000
    assert detect_gap("BTCUSDT", "1h", t, t + H, ms, "k") is None  # contiguous
    one = detect_gap("BTCUSDT", "1h", t, t + 2 * H, ms, "k")
    assert (one.first_missing_open, one.missing_intervals, one.aligned_to_stream) == (t + H, 1, True)
    assert detect_gap("BTCUSDT", "1h", t, t + 5 * H, ms, "k").missing_intervals == 4
    off = detect_gap("BTCUSDT", "1h", t, t + 2 * H + timedelta(minutes=30), ms, "k")  # 10:00 then 12:30
    assert (off.first_missing_open, off.missing_intervals, off.aligned_to_stream) == (t + H, 2, False)
    assert detect_gap("BTCUSDT", "1h", t, t + timedelta(minutes=30), ms, "k") is None  # overlap is not a gap
    micro = detect_gap("BTCUSDT", "1h", t, t + H + timedelta(microseconds=1), ms, "k")
    assert micro.missing_intervals == 1 and not micro.aligned_to_stream  # exact, no float rounding


def test_gap_identity_is_stable_and_separate_from_content():
    t = datetime(2026, 1, 1, 11, tzinfo=UTC)
    assert gap_id("BTCUSDT", "1h", t) == hand_id("BTCUSDT", "1h", "2026-01-01T11:00:00+00:00")  # hashed by hand
    assert gap_id("BTCUSDT", "1h", t.astimezone(PLUS7)) == gap_id("BTCUSDT", "1h", t)
    assert gap_id("ETHUSDT", "1h", t) != gap_id("BTCUSDT", "1h", t) != gap_id("BTCUSDT", "4h", t)
    a = detect_gap("BTCUSDT", "1h", t - H, t + H, 3_600_000, "k1")
    b = detect_gap("BTCUSDT", "1h", t - H, t + 2 * H, 3_600_000, "k2")
    assert a.gap_id == b.gap_id and a.fingerprint != b.fingerprint  # same missing opening, different content
    with pytest.raises(FrozenInstanceError):
        a.missing_intervals = 5  # type: ignore[misc]


# ---- in the exchange ---------------------------------------------------------------------------------------------
def test_first_and_contiguous_bars_report_nothing(cfg):
    ex, _ = _setup(cfg)
    for i in range(4):
        ex.on_bar(_bar(i, *QUIET))
    assert ex.bar_gaps == ()


def test_one_and_several_missing_intervals(cfg):
    ex, _ = _setup(cfg)
    ex.on_bar(_bar(0, *QUIET))
    one = _bar(2, *QUIET)
    ex.on_bar(one)
    ex.on_bar(_bar(6, *QUIET))
    assert gaps(ex) == [(NOW + H, 1, True, one.key), (NOW + 3 * H, 3, True, _bar(6, *QUIET).key)]
    assert ex.reconcile() == []  # data quality is not an accounting fault


def test_an_off_grid_opening_is_counted_and_flagged_but_never_refused(cfg):
    ex, _ = _setup(cfg)
    ex.on_bar(_bar(0, *QUIET))
    t = NOW + 2 * H + timedelta(minutes=30)
    odd = Bar("BTCUSDT", "1h", t, t + H, D(100800), D(101000), D(100000), D(100800), D(100), True)
    ex.on_bar(odd)
    got = [(g.missing_intervals, g.aligned_to_stream, g.first_missing_open) for g in ex.bar_gaps]
    assert got == [(2, False, NOW + H)]


def test_an_offset_revealing_bar_gives_utc_values(cfg):
    ex, _ = _setup(cfg)
    ex.on_bar(shifted(_bar(0, *QUIET)))
    ex.on_bar(shifted(_bar(3, *QUIET)))
    [g] = ex.bar_gaps
    assert g.first_missing_open == NOW + H and g.first_missing_open.utcoffset() == timedelta(0)
    assert g.revealed_by_bar_key == _bar(3, *QUIET).key and "+07:00" not in repr(g)


def test_refusals_and_replays_never_create_a_gap(cfg):
    ex, _ = _setup(cfg)
    a, c = _bar(0, *QUIET), _bar(3, *QUIET)
    ex.on_bar(a)
    ex.on_bar(c)
    before = everything(ex)
    ex.on_bar(c)  # same-key replay
    ex.on_bar(a)  # older known replay
    with pytest.raises(BarConflictError):
        ex.on_bar(replace(c, volume=D("1")))
    with pytest.raises(BarOrderError):
        ex.on_bar(_bar(1, *QUIET))  # older unknown: refused, the gap stays as reported
    assert everything(ex) == before and len(ex.bar_gaps) == 1


def test_streams_and_symbols_are_independent(cfg):
    ex, _ = _setup(cfg)
    ex.on_bar(_bar(0, *QUIET))
    def eth(i):
        return Bar("ETHUSDT", "1h", NOW + i * H, NOW + (i + 1) * H, D(3000), D(3010), D(2990), D(3000), D(1), True)

    ex.on_bar(eth(0))
    ex.on_bar(eth(1))  # contiguous for ETH: no gap although BTC is far behind
    ex.on_bar(eth(5))
    assert [(g.symbol, g.missing_intervals) for g in ex.bar_gaps] == [("ETHUSDT", 3)]


def test_the_public_view_cannot_change_internal_state(cfg):
    ex, _ = _setup(cfg)
    ex.on_bar(_bar(0, *QUIET))
    ex.on_bar(_bar(3, *QUIET))
    view = ex.bar_gaps
    assert isinstance(view, tuple)
    with pytest.raises(TypeError):
        view[0] = None  # type: ignore[index]
    assert ex.bar_gaps == view and len(ex._bar_gaps) == 1


# ---- atomicity ---------------------------------------------------------------------------------------------------
class _FailingTable(dict):
    def __setitem__(self, k, v):
        raise RuntimeError("injected")


@pytest.mark.parametrize("table", ["_bound_timeframe", "_marks", "_bars", "_checkpoint"])
def test_a_failure_in_publication_leaves_no_gap_and_the_retry_records_one(cfg, monkeypatch, table):
    ex, _ = _setup(cfg)
    ex.on_bar(_bar(0, *QUIET))
    before = everything(ex)
    c = _bar(3, *QUIET)
    monkeypatch.setattr(ex, table, _FailingTable(getattr(ex, table)))
    with pytest.raises(RuntimeError, match="injected"):
        ex.on_bar(c)
    monkeypatch.undo()
    assert ex.bar_gaps == () and ex._gap_ids == {} and everything(ex) == before
    ex.on_bar(c)
    assert len(ex.bar_gaps) == 1 and len(ex._gap_ids) == 1
    ex.on_bar(c)
    assert len(ex.bar_gaps) == 1  # a committed replay adds nothing


def test_a_failure_after_the_gap_was_appended_removes_exactly_that_gap(cfg, monkeypatch):
    ex, _ = _setup(cfg)
    ex.on_bar(_bar(0, *QUIET))
    ex.on_bar(_bar(2, *QUIET))  # gap 1, committed
    first = ex.bar_gaps
    monkeypatch.setattr(ex, "_bound_timeframe", _FailingTable(ex._bound_timeframe))  # the write after the gap append
    with pytest.raises(RuntimeError):
        ex.on_bar(_bar(5, *QUIET))
    monkeypatch.undo()
    assert ex.bar_gaps == first and set(ex._gap_ids) == {g.gap_id for g in first}  # earlier gaps and ids survive


def test_a_numeric_failure_on_the_revealing_bar_records_no_gap_and_the_retry_records_one(cfg, monkeypatch):
    ex, order = _setup(cfg)
    ex.on_bar(_bar(0, *QUIET))
    reveal = _bar(3, *ENTRY_BAR)
    monkeypatch.setattr(mod, "Fill", lambda *a, **k: (_ for _ in ()).throw(NumericError("secret")))
    with pytest.raises(NumericError, match="secret"):
        ex.on_bar(reveal)
    assert ex.bar_gaps == () and ex.halted and reveal.key not in ex._bars  # the existing halt behaviour is unchanged
    monkeypatch.undo()
    ex.on_bar(reveal)
    assert len(ex.bar_gaps) == 1 and order.status.value == "CANCELED" and not ex.fills


def test_same_id_and_same_content_is_a_noop_and_different_content_is_a_conflict(cfg):
    ex, _ = _setup(cfg)
    ex.on_bar(_bar(0, *QUIET))
    ex.on_bar(_bar(3, *QUIET))
    [g] = ex.bar_gaps
    ex._record_gap(g)
    assert ex.bar_gaps == (g,)
    with pytest.raises(BarConflictError):
        ex._record_gap(replace(g, missing_intervals=9))
    assert ex.bar_gaps == (g,)


def test_a_halted_or_blocked_exchange_still_records_the_gap(cfg):
    ex, _ = _setup(cfg)
    ex.on_bar(_bar(0, *QUIET))
    ex.halt(now=NOW)
    ex.on_bar(_bar(4, *QUIET))
    assert len(ex.bar_gaps) == 1


# ---- observation only --------------------------------------------------------------------------------------------
def test_the_same_accepted_sequence_gives_the_same_fills_and_ledger_with_gap_reporting_active(cfg, monkeypatch):
    """Gap bookkeeping must not alter trading: run one sequence with a gap and once with detection switched off."""
    def run(on):
        if not on:
            monkeypatch.setattr(mod, "detect_gap", lambda *a, **k: None)
        ex, _ = _setup(cfg)
        for i, b in ((0, ENTRY_BAR), (3, QUIET), (4, ("90000", "90500", "88000", "89000"))):
            ex.on_bar(_bar(i, *b))
        out = ([vars(f) for f in ex.fills], [e.lines for e in ex.ledger.entries], ex.cash, list(ex.risk_events),
               ex.reconcile(), len(ex.bar_gaps))
        monkeypatch.undo()
        return out
    with_gaps, without = run(True), run(False)
    assert with_gaps[-1] == 1 and without[-1] == 0 and with_gaps[:-1] == without[:-1]
    assert with_gaps[0] and with_gaps[4] == []


def test_failing_marks_still_roll_back_with_a_gap_bar(cfg, monkeypatch):
    ex, _ = _setup(cfg)
    ex.on_bar(_bar(0, *QUIET))
    monkeypatch.setattr(ex, "_marks", _FailingMarks(ex._marks))
    with pytest.raises(RuntimeError):
        ex.on_bar(_bar(4, *QUIET))
    assert ex.bar_gaps == ()
    assert UTC is not None
