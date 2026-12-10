"""M4.3: confluence scoring, regime mapping and explanations. Scores are checked against hand-calculated values."""
import dataclasses
import itertools
import random

import pytest

from tradeplat.analytics.structure import Trend
from tradeplat.analytics.volatility import Regime as VolRegime
from tradeplat.core.schemas import Regime
from tradeplat.core.timeframes import Timeframe
from tradeplat.strategies.contract import Evidence, Stance
from tradeplat.strategies.contract import EvidenceCategory as C
from tradeplat.strategies.errors import InvalidConfig, InvalidSignal
from tradeplat.strategies.explanations import STANDING_LIMITATIONS, build_explanation
from tradeplat.strategies.scoring import (
    CONFIDENCE_LABEL,
    DEFAULT_WEIGHTS,
    ScoringConfig,
    map_regime,
    score_evidence,
)

H = Timeframe.H1.duration_ms
OPEN = 1_700_000_000_000 // H * H
DECISION = OPEN + H + 2000
S, X, N = Stance.SUPPORTS, Stance.CONTRADICTS, Stance.NEUTRAL


def cfg(**over):
    base = dict(strategy_id="scoring", strategy_version="1", config_version=1)
    return ScoringConfig(**{**base, **over})


def ev(cat: C, name: str, stance: Stance = S, *, avail: int = DECISION, open_ms: int = OPEN):
    return Evidence(cat, name, 1.5, Timeframe.H1, open_ms, avail, stance, f"{name} explanation")


def score(items, **over):
    return score_evidence(cfg(**over), items, DECISION)


ALL_SUPPORT = [ev(c, c.value) for c in C]


# ---------- configuration ----------

def test_default_weights_and_hash():
    c = cfg()
    assert dict(c.weights) == {"trend": 0.25, "momentum": 0.20, "structure": 0.20, "volume": 0.15,
                               "volatility": 0.10, "higher_timeframe": 0.10}
    assert sum(w for _, w in c.weights) == pytest.approx(1.0)
    assert c.weight(C.VOLUME) == 0.15 and c.config_hash == cfg().config_hash
    assert cfg(config_version=2).config_hash != c.config_hash
    assert cfg(required_categories=()).config_hash != c.config_hash
    other = tuple((k, w) for k, w in (("trend", 0.30), *DEFAULT_WEIGHTS[1:3], DEFAULT_WEIGHTS[3], DEFAULT_WEIGHTS[4],
                                      ("higher_timeframe", 0.05)))
    assert cfg(weights=other).config_hash != c.config_hash


@pytest.mark.parametrize("weights", [
    tuple((k, w * 1.1) for k, w in DEFAULT_WEIGHTS),  # sums to 1.1
    tuple((k, w * 0.9) for k, w in DEFAULT_WEIGHTS),  # sums to 0.9
    (("trend", 1.0),),  # missing categories
    tuple(reversed(DEFAULT_WEIGHTS)),  # wrong order
    (("trend", -0.25), *DEFAULT_WEIGHTS[1:4], ("volatility", 0.35), ("higher_timeframe", 0.10)),  # negative
    (("trend", float("nan")), *DEFAULT_WEIGHTS[1:]),
    (("trend", float("inf")), *DEFAULT_WEIGHTS[1:]),
    (("trend", True), *DEFAULT_WEIGHTS[1:]),
    (("trend", 1.5), *DEFAULT_WEIGHTS[1:]),
    [("trend", 1.0)],
    (("trend", 0.25, 1), *DEFAULT_WEIGHTS[1:]),
    ("trend",),
])
def test_bad_weights_are_refused(weights):
    with pytest.raises(InvalidConfig):
        cfg(weights=weights)


def test_bad_required_categories_and_identity():
    for req in (("nope",), ("trend", "trend"), ["trend"], (C.TREND,)):
        with pytest.raises(InvalidConfig):
            cfg(required_categories=req)
    with pytest.raises(InvalidConfig):
        cfg(strategy_id="")
    with pytest.raises(dataclasses.FrozenInstanceError):
        cfg().weights = ()  # type: ignore[misc]
    one = (("trend", 1.0), ("momentum", 0.0), ("structure", 0.0), ("volume", 0.0), ("volatility", 0.0),
           ("higher_timeframe", 0.0))
    assert cfg(weights=one).weight(C.TREND) == 1.0  # boundary weights 0 and 1 are valid


# ---------- scoring against hand-calculated references ----------

def test_everything_supports_scores_exactly_one():
    r = score(ALL_SUPPORT)
    assert r.score == 1.0 and r.available and r.missing_categories == () and r.label == CONFIDENCE_LABEL
    assert [c.contribution for c in r.contributions] == pytest.approx([0.25, 0.20, 0.20, 0.15, 0.10, 0.10])


def test_hand_calculated_mixed_case():
    items = [
        ev(C.TREND, "ema"), ev(C.TREND, "adx"), ev(C.TREND, "slope", X),  # 2 of 3 support -> 2/3 * .25
        ev(C.MOMENTUM, "rsi", X),  # 0 of 1 -> 0
        ev(C.STRUCTURE, "bos"),  # 1 of 1 -> .20
        ev(C.VOLUME, "rvol", N),  # neutral only -> 0
        ev(C.VOLATILITY, "atr"), ev(C.VOLATILITY, "bbw", X),  # 1 of 2 -> .05
    ]  # higher_timeframe is missing
    r = score(items, required_categories=())
    assert r.score == pytest.approx(0.25 * 2 / 3 + 0.20 + 0.05)
    by = {c.category: c for c in r.contributions}
    assert (by[C.TREND].supports, by[C.TREND].contradicts, by[C.TREND].neutral) == (2, 1, 0)
    assert by[C.VOLUME].neutral == 1 and by[C.VOLUME].fraction == 0.0 and not by[C.VOLUME].missing
    assert by[C.HIGHER_TIMEFRAME].missing and r.missing_categories == (C.HIGHER_TIMEFRAME,)


def test_category_contribution_is_capped_and_correlated_indicators_do_not_multiply():
    one = score([ev(C.MOMENTUM, "rsi")], required_categories=())
    many = score([ev(C.MOMENTUM, n) for n in ("rsi", "macd", "stoch", "cci", "roc")], required_categories=())
    assert one.score == many.score == 0.20  # five correlated votes equal one
    assert max(c.contribution for c in many.contributions) <= 0.20
    mixed = score([ev(C.MOMENTUM, n) for n in ("rsi", "macd", "stoch")] + [ev(C.MOMENTUM, "cci", X)],
                  required_categories=())
    assert mixed.score == pytest.approx(0.20 * 0.75)  # a dissenter reduces it; it never goes negative


def test_contradiction_reduces_and_neutral_does_nothing():
    base = score([ev(C.TREND, "a"), ev(C.STRUCTURE, "b")]).score
    worse = score([ev(C.TREND, "a"), ev(C.STRUCTURE, "b"), ev(C.TREND, "c", X)]).score
    same = score([ev(C.TREND, "a"), ev(C.STRUCTURE, "b"), ev(C.TREND, "c", N)]).score
    assert worse < base and same == base
    only_contra = score([ev(C.TREND, "a", X)])
    assert only_contra.score == 0.0 and only_contra.available  # present, scores zero, never negative


def test_missing_required_category_is_unavailable_and_weights_are_not_redistributed():
    r = score([ev(C.MOMENTUM, "rsi")])  # trend is required by default
    assert r.score is None and not r.available and r.missing_required == (C.TREND,)
    r2 = score([ev(C.TREND, "ema")])
    assert r2.score == 0.25 and r2.missing_required == ()  # the five missing weights are not shared out
    r3 = score([ev(C.TREND, "ema")], required_categories=("trend", "volume", "structure"))
    assert r3.score is None and set(r3.missing_required) == {C.STRUCTURE, C.VOLUME}
    assert score([]).score is None and score([], required_categories=()).score == 0.0


def test_exact_score_boundaries():
    assert score(ALL_SUPPORT).score == 1.0
    assert score([ev(c, c.value, X) for c in C]).score == 0.0
    assert 0.0 <= score([ev(C.TREND, "a"), ev(C.TREND, "b", X)]).score <= 1.0


def test_permutation_invariance_and_determinism():
    items = [ev(C.TREND, "a"), ev(C.TREND, "b", X), ev(C.MOMENTUM, "c"), ev(C.VOLUME, "d", N), ev(C.STRUCTURE, "e"),
             ev(C.VOLATILITY, "f", X), ev(C.HIGHER_TIMEFRAME, "g")]
    ref = score(items)
    for perm in itertools.islice(itertools.permutations(items), 200):
        assert score(perm) == ref
    rng = random.Random(7)  # noqa: S311
    for _ in range(20):
        shuffled = items[:]
        rng.shuffle(shuffled)
        assert score(shuffled) == ref and score(iter(shuffled)) == ref
    assert score(items) == score(items)


# ---------- evidence validation ----------

def test_evidence_validation():
    with pytest.raises(InvalidSignal, match="not available"):
        score([ev(C.TREND, "future", avail=DECISION + 1)])
    assert score([ev(C.TREND, "boundary", avail=DECISION)]).available  # equality allowed
    with pytest.raises(InvalidSignal, match="duplicate"):
        score([ev(C.TREND, "ema"), ev(C.TREND, "ema")])
    with pytest.raises(InvalidSignal, match="duplicate"):
        score([ev(C.TREND, "ema", S), ev(C.TREND, "ema", X)])  # a contradictory duplicate record
    assert score([ev(C.TREND, "ema", open_ms=OPEN - H, avail=OPEN + 2000), ev(C.TREND, "ema")]).available
    with pytest.raises(InvalidSignal):
        score([ev(C.TREND, "x"), "not evidence"])  # type: ignore[list-item]
    for bad in (True, -1, 1.5):
        with pytest.raises(InvalidSignal):
            score_evidence(cfg(), [], bad)  # type: ignore[arg-type]
    with pytest.raises(InvalidSignal):  # evidence itself refuses non-finite values
        Evidence(C.TREND, "n", float("nan"), Timeframe.H1, OPEN, DECISION, S, "x")


# ---------- regime mapping ----------

EXPECTED = {
    (Trend.UP, VolRegime.EXPANSION): Regime.STRONG_UPTREND,
    (Trend.UP, VolRegime.NORMAL): Regime.WEAK_UPTREND,
    (Trend.UP, VolRegime.CONTRACTION): Regime.WEAK_UPTREND,
    (Trend.DOWN, VolRegime.EXPANSION): Regime.STRONG_DOWNTREND,
    (Trend.DOWN, VolRegime.NORMAL): Regime.WEAK_DOWNTREND,
    (Trend.DOWN, VolRegime.CONTRACTION): Regime.WEAK_DOWNTREND,
    (Trend.RANGE, VolRegime.EXPANSION): Regime.VOLATILITY_EXPANSION,
    (Trend.RANGE, VolRegime.NORMAL): Regime.SIDEWAYS,
    (Trend.RANGE, VolRegime.CONTRACTION): Regime.LOW_VOLATILITY,
}


def test_regime_mapping_covers_every_combination():
    for t, v in itertools.product([*Trend, None], [*VolRegime, None]):
        got = map_regime(t, v)
        if (t, v) in EXPECTED:
            assert got is EXPECTED[(t, v)], (t, v)
        else:
            assert got is Regime.UNKNOWN, (t, v)  # undefined or missing inputs never invent a regime
    assert len(EXPECTED) == 9 and all(map_regime(Trend.UNDEFINED, v) is Regime.UNKNOWN for v in VolRegime)
    assert all(map_regime(t, VolRegime.UNDEFINED) is Regime.UNKNOWN for t in Trend)


# ---------- explanations ----------

def test_explanation_is_canonical_complete_and_immutable():
    items = [ev(C.VOLUME, "rvol", N), ev(C.TREND, "ema"), ev(C.MOMENTUM, "rsi", X), ev(C.TREND, "adx"),
             ev(C.STRUCTURE, "bos")]
    r = score(items)
    exp = build_explanation(r, items, DECISION, ("close below 100",))
    assert exp.score == r.score and exp.confidence_label == CONFIDENCE_LABEL == "UNCALIBRATED_RESEARCH_SCORE"
    assert [e.name for e in exp.supporting] == ["bos", "adx", "ema"]  # canonical: category, then name
    assert [(e.category.value, e.name) for e in exp.supporting] == sorted((e.category.value, e.name)
                                                                          for e in exp.supporting)
    assert [e.name for e in exp.contradicting] == ["rsi"] and [e.name for e in exp.neutral] == ["rvol"]
    assert all(e.source_candle_open_ms == OPEN and e.available_at_ms == DECISION for e in exp.supporting)
    assert exp.missing_categories == (C.VOLATILITY, C.HIGHER_TIMEFRAME) and exp.invalidation_conditions == (
        "close below 100",)
    assert set(STANDING_LIMITATIONS) <= set(exp.risks) and any("momentum/rsi contradicts" in x for x in exp.risks)
    assert any("volatility" in x and "not redistributed" in x for x in exp.risks)
    for perm in itertools.islice(itertools.permutations(items), 60):
        assert build_explanation(score(perm), perm, DECISION, ("close below 100",)) == exp
    with pytest.raises(dataclasses.FrozenInstanceError):
        exp.score = 1.0  # type: ignore[misc]
    assert isinstance(exp.supporting, tuple) and isinstance(exp.risks, tuple)


def test_explanation_rejections_and_wording():
    items = [ev(C.TREND, "ema")]
    r = score(items)
    for bad in ((), ("",), (" ",), (5,)):
        with pytest.raises(InvalidSignal):
            build_explanation(r, items, DECISION, bad)  # type: ignore[arg-type]
    with pytest.raises(InvalidSignal):
        build_explanation(r, [ev(C.TREND, "ema"), ev(C.MOMENTUM, "extra")], DECISION, ("x",))  # not the scored set
    with pytest.raises(InvalidSignal):
        build_explanation(r, [ev(C.TREND, "ema", avail=DECISION + 1)], DECISION, ("x",))
    unavailable = score([ev(C.MOMENTUM, "rsi")])
    exp = build_explanation(unavailable, [ev(C.MOMENTUM, "rsi")], DECISION, ("x",))
    assert exp.score is None
    text = " ".join(exp.risks + STANDING_LIMITATIONS).lower()
    assert "not a probability" in text and "probability of profit" in text
    for word in ("buy", "sell", "place an order", "win rate"):
        assert word not in text
