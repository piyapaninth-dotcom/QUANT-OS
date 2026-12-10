"""The pure backfill planner (M2-C2b). Expected slot sets are built independently of the planner's own arithmetic."""
import ast
import random
from pathlib import Path

import pytest

from tradeplat.core.config import ROOT
from tradeplat.core.timeframes import MONDAY_ANCHOR_MS, Timeframe
from tradeplat.market_data.backfill_plan import (
    DEFAULT_MAX_REQUESTS,
    HARD_MAX_REQUESTS,
    MAX_CANDLES_PER_REQUEST,
    BackfillPlan,
    InvalidBackfillInput,
    plan_backfill,
)
from tradeplat.market_data.models import Exchange
from tradeplat.market_data.validation import Gap, find_gaps

WEEK = Timeframe.W1.duration_ms
ORIGIN = MONDAY_ANCHOR_MS + 2_800 * WEEK  # a Monday: on every grid
H1 = Timeframe.H1
D = H1.duration_ms
SERIES = (Exchange.BINANCE, "BTCUSDT", H1)


def slot(tf, n):
    """The n-th slot after the origin, by plain multiplication."""
    return ORIGIN + n * tf.duration_ms


def gap(tf, first_n, last_n):
    return Gap(slot(tf, first_n), slot(tf, last_n), last_n - first_n + 1)


def slots_of(tf, *ranges):
    """The set of open times in the given inclusive slot-number ranges, built one by one."""
    out = set()
    for first_n, last_n in ranges:
        for n in range(first_n, last_n + 1):
            out.add(slot(tf, n))
    return out


def plan(gaps, *, tf=H1, target=(0, 100_000), **kw):
    series = (Exchange.BINANCE, "BTCUSDT", tf)
    return plan_backfill(series, slot(tf, target[0]), slot(tf, target[1]), gaps, **kw)


def planned_slots(p: BackfillPlan, tf=H1):
    out = []
    for r in p.requests:
        out += list(range(r.start_ms, r.end_ms + 1, tf.duration_ms))
    return out


def deferred_slots(p: BackfillPlan, tf=H1):
    out = []
    for g in p.remaining_gaps:
        out += list(range(g.first_open_ms, g.last_open_ms + 1, tf.duration_ms))
    return out


# --- shape and accounting ---

def test_no_gaps_means_an_empty_plan_that_covers_everything():
    p = plan([])
    assert p.requests == () and p.total_missing_slots == p.requested_slots == p.deferred_slots == 0
    assert p.remaining_gaps == () and p.covers_all_missing is True


def test_one_missing_slot_is_one_request_of_one_slot():
    p = plan([gap(H1, 7, 7)])
    assert [(r.start_ms, r.end_ms, r.slots) for r in p.requests] == [(slot(H1, 7), slot(H1, 7), 1)]
    assert p.covers_all_missing and p.total_missing_slots == 1


def test_exactly_one_thousand_slots_is_one_request():
    p = plan([gap(H1, 10, 1009)])
    assert len(p.requests) == 1 and p.requests[0].slots == 1000
    assert (p.requests[0].start_ms, p.requests[0].end_ms) == (slot(H1, 10), slot(H1, 1009))
    assert p.covers_all_missing


def test_one_thousand_and_one_slots_is_a_thousand_then_one():
    p = plan([gap(H1, 10, 1010)])
    assert [r.slots for r in p.requests] == [1000, 1]
    assert p.requests[1].start_ms == slot(H1, 1010) == p.requests[1].end_ms
    assert set(planned_slots(p)) == slots_of(H1, (10, 1010)) and len(planned_slots(p)) == 1001


def test_disjoint_gaps_are_planned_oldest_first_whatever_the_input_order():
    gaps = [gap(H1, 500, 502), gap(H1, 5, 6), gap(H1, 100, 100)]
    p = plan(gaps)
    assert [r.start_ms for r in p.requests] == [slot(H1, 5), slot(H1, 100), slot(H1, 500)]
    assert plan(list(reversed(gaps))) == p
    assert set(planned_slots(p)) == slots_of(H1, (5, 6), (100, 100), (500, 502))


def test_a_gap_is_never_merged_with_another_and_requests_never_cross_a_present_slot():
    p = plan([gap(H1, 0, 1), gap(H1, 3, 4)])  # slot 2 is stored
    assert [(r.start_ms, r.end_ms) for r in p.requests] == [(slot(H1, 0), slot(H1, 1)), (slot(H1, 3), slot(H1, 4))]
    assert slot(H1, 2) not in planned_slots(p)


def test_leading_and_trailing_missing_ranges_inside_the_target():
    p = plan([gap(H1, 0, 4), gap(H1, 96, 100)], target=(0, 100))
    assert set(planned_slots(p)) == slots_of(H1, (0, 4), (96, 100)) and p.covers_all_missing


@pytest.mark.parametrize("tf", [Timeframe.D1, Timeframe.W1, Timeframe.M1, Timeframe.H4], ids=lambda t: t.value)
def test_daily_weekly_and_other_grids(tf):
    p = plan([gap(tf, 3, 1100)], tf=tf)
    assert [r.slots for r in p.requests] == [1000, 98]
    assert set(planned_slots(p, tf)) == slots_of(tf, (3, 1100))
    for r in p.requests:
        assert tf.is_aligned(r.start_ms) and tf.is_aligned(r.end_ms)


def test_weekly_requests_sit_on_the_monday_grid():
    p = plan([gap(Timeframe.W1, 0, 2)], tf=Timeframe.W1)
    r = p.requests[0]
    assert (r.start_ms - MONDAY_ANCHOR_MS) % WEEK == 0 and r.start_ms == ORIGIN
    with pytest.raises(InvalidBackfillInput):  # a Thursday-epoch week start is not a week
        plan_backfill((Exchange.BINANCE, "BTCUSDT", Timeframe.W1), 0, 3 * WEEK, [])


# --- budget ---

def test_the_default_budget_is_four_requests_and_the_rest_is_deferred_and_reported():
    p = plan([gap(H1, 0, 4_999)])  # five full pages
    assert DEFAULT_MAX_REQUESTS == 4 and len(p.requests) == 4
    assert (p.requested_slots, p.deferred_slots, p.total_missing_slots) == (4000, 1000, 5000)
    assert p.remaining_gaps == (gap(H1, 4000, 4999),) and p.covers_all_missing is False
    assert set(planned_slots(p)) | set(deferred_slots(p)) == slots_of(H1, (0, 4_999))
    assert not set(planned_slots(p)) & set(deferred_slots(p))


def test_truncation_inside_a_gap_leaves_the_exact_remainder():
    p = plan([gap(H1, 0, 1_499), gap(H1, 3_000, 3_010)], max_requests=1)
    assert p.requests[0].slots == 1000
    assert p.remaining_gaps == (gap(H1, 1000, 1_499), gap(H1, 3000, 3010)) and p.deferred_slots == 511


def test_a_smaller_page_size_is_honoured():
    p = plan([gap(H1, 0, 24)], max_candles_per_request=10)
    assert [r.slots for r in p.requests] == [10, 10, 5]


def test_a_budget_of_exactly_enough_requests_covers_everything():
    p = plan([gap(H1, 0, 2_999)], max_requests=3)
    assert len(p.requests) == 3 and p.covers_all_missing and p.remaining_gaps == ()


@pytest.mark.parametrize("kw", [
    {"max_requests": 0}, {"max_requests": HARD_MAX_REQUESTS + 1}, {"max_requests": -1}, {"max_requests": True},
    {"max_requests": 2.0}, {"max_requests": "4"}, {"max_candles_per_request": 0},
    {"max_candles_per_request": MAX_CANDLES_PER_REQUEST + 1}, {"max_candles_per_request": True},
    {"max_candles_per_request": 10.0},
])
def test_an_invalid_budget_is_refused(kw):
    with pytest.raises(InvalidBackfillInput):
        plan([gap(H1, 0, 1)], **kw)


def test_the_hard_maximums_are_accepted():
    p = plan([gap(H1, 0, 20_000)], max_requests=HARD_MAX_REQUESTS, max_candles_per_request=MAX_CANDLES_PER_REQUEST)
    assert len(p.requests) == 16 and all(r.slots <= 1000 for r in p.requests)


def test_a_huge_gap_costs_only_the_budget_not_the_gap_size():
    p = plan([gap(Timeframe.M1, 0, 50_000_000)], tf=Timeframe.M1, target=(0, 60_000_000))
    assert len(p.requests) == 4 and p.deferred_slots == 50_000_001 - 4000 and not p.covers_all_missing


# --- refusals ---

@pytest.mark.parametrize("bad, why", [
    ([gap(H1, 5, 8), gap(H1, 8, 9)], "overlap by one slot"),
    ([gap(H1, 5, 8), gap(H1, 6, 7)], "nested"),
    ([gap(H1, 5, 8), gap(H1, 5, 8)], "duplicate"),
    ([gap(H1, 5, 8), gap(H1, 9, 10)], "adjacent: not a canonical gap list"),
    ([Gap(slot(H1, 5) + 1, slot(H1, 6), 2)], "unaligned start"),
    ([Gap(slot(H1, 6), slot(H1, 5), 0)], "end before start"),
    ([Gap(slot(H1, 5), slot(H1, 8), 3)], "count does not match"),
    ([gap(H1, 100_001, 100_002)], "after the target"),
    ([Gap(slot(H1, -1), slot(H1, 2), 4)], "before the target"),
    (["not a gap"], "wrong type"),
    ([(slot(H1, 1), slot(H1, 2), 2)], "a tuple is not a Gap"),
])
def test_malformed_overlapping_or_out_of_target_gaps_are_refused_not_merged(bad, why):
    with pytest.raises(InvalidBackfillInput):
        plan(bad)


@pytest.mark.parametrize("series", [
    None, (Exchange.BINANCE, "BTCUSDT"), ("binance", "BTCUSDT", H1), (Exchange.BINANCE, "btc", H1),
    (Exchange.BINANCE, "BTCUSDT", "1h"), (Exchange.BINANCE, 5, H1),
])
def test_a_malformed_series_is_refused(series):
    with pytest.raises(InvalidBackfillInput):
        plan_backfill(series, slot(H1, 0), slot(H1, 10), [])  # type: ignore[arg-type]


@pytest.mark.parametrize("start, end", [
    (ORIGIN + 1, ORIGIN + D), (ORIGIN, ORIGIN + D + 5), (ORIGIN + D, ORIGIN), (True, ORIGIN), (ORIGIN, 1.5 * D),
    ("0", ORIGIN),
])
def test_an_unaligned_inverted_or_non_integer_target_is_refused(start, end):
    with pytest.raises(InvalidBackfillInput):
        plan_backfill(SERIES, start, end, [])


def test_gaps_must_be_a_sequence():
    for bad in ("abc", None, 5, {gap(H1, 1, 2)}):
        with pytest.raises(InvalidBackfillInput):
            plan(bad)


# --- determinism, purity, independence from the planner's own arithmetic ---

def test_identical_inputs_give_identical_plans_and_inputs_are_not_mutated():
    gaps = [gap(H1, 40, 3_100), gap(H1, 4, 9)]
    snapshot = list(gaps)
    assert plan(gaps) == plan(list(gaps)) == plan(tuple(gaps))
    assert gaps == snapshot
    assert plan(gaps).__hash__ is not None


def test_random_gap_sets_are_covered_exactly_against_independently_built_slot_sets():
    rng = random.Random(20261210)  # noqa: S311  seeded test data, not security
    for _ in range(60):
        present = {n for n in range(0, 2_600) if rng.random() < 0.55}
        gaps = find_gaps([slot(H1, n) for n in present], H1, slot(H1, 0), slot(H1, 2_599))
        expected_missing = {slot(H1, n) for n in range(0, 2_600) if n not in present}
        budget = rng.randint(1, 16)
        p = plan(gaps, target=(0, 2_599), max_requests=budget, max_candles_per_request=rng.choice([1, 7, 100, 1000]))
        got, left = planned_slots(p), deferred_slots(p)
        assert len(got) == len(set(got)) and not set(got) & set(left)  # no overlap, no repeat
        assert set(got) | set(left) == expected_missing  # nothing lost, nothing invented
        assert set(got).isdisjoint({slot(H1, n) for n in present})  # nothing already stored
        assert p.requested_slots == len(got) and p.deferred_slots == len(left)
        assert p.total_missing_slots == len(expected_missing)
        assert p.covers_all_missing == (not left) and len(p.requests) <= budget
        assert got == sorted(got)  # oldest first
        assert all(r.slots <= 1000 and H1.is_aligned(r.start_ms) for r in p.requests)


def test_the_plan_is_immutable():
    p = plan([gap(H1, 0, 3)])
    with pytest.raises(AttributeError):
        p.deferred_slots = 5  # type: ignore[misc]
    with pytest.raises(AttributeError):
        p.requests[0].slots = 9  # type: ignore[misc]


def test_the_module_has_no_io_imports_and_no_clock_or_randomness():
    source = Path(ROOT, "tradeplat", "market_data", "backfill_plan.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported |= {a.name.split(".")[0] for a in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module)
    allowed = {"re", "collections.abc", "dataclasses", "tradeplat.core.timeframes", "tradeplat.market_data.models",
               "tradeplat.market_data.validation"}
    assert imported <= allowed, imported - allowed
    for banned in ("time.", "datetime", "random", "sqlalchemy", "httpx", "os.", "open("):
        assert banned not in source.replace("datetime ", ""), banned
    assert not any(isinstance(n, ast.Global) for n in ast.walk(tree))
