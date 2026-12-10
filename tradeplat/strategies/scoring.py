"""Category-based confluence scoring (M4.3). An uncalibrated research score, NOT a probability.

Formula. Evidence is grouped by category. For each category with at least one supporting or contradicting item,
    fraction = supports / (supports + contradicts)       (neutral items count for neither; neutral-only -> 0)
    contribution = weight[category] * fraction
    score = sum of contributions                         (weights are non-negative and sum to 1, so score is in [0, 1])
A category therefore contributes at most its weight, however many indicators speak in it: three correlated momentum
indicators that agree give the same 1.0 fraction as one, and one dissenter among them lowers it. Only the counts per
stance matter, so the order of the evidence never matters. A category with no evidence at all is MISSING: it adds 0 and
its weight is NOT given to other categories. If a category the config requires is missing, the result is unavailable
(score None), never a number computed from what is left. The weights are provisional research defaults.

Regime mapping (`map_regime`) turns the M3 trend and volatility regime into the core Regime. It only labels; it makes
no trading decision. UP or DOWN with volatility EXPANSION is STRONG, otherwise WEAK (an assumption, documented here);
RANGE is LOW_VOLATILITY with CONTRACTION, VOLATILITY_EXPANSION with EXPANSION, else SIDEWAYS. Any missing or UNDEFINED
input gives UNKNOWN, so a bullish regime is never invented from missing evidence.
"""
import math
from collections.abc import Iterable
from dataclasses import dataclass

from tradeplat.analytics.structure import Trend
from tradeplat.analytics.volatility import Regime as VolRegime
from tradeplat.core.schemas import Regime
from tradeplat.strategies.config import StrategyConfig, check_weight
from tradeplat.strategies.contract import Evidence, EvidenceCategory, Stance
from tradeplat.strategies.errors import InvalidConfig, InvalidSignal

CONFIDENCE_LABEL = "UNCALIBRATED_RESEARCH_SCORE"
CATEGORIES = tuple(EvidenceCategory)
DEFAULT_WEIGHTS = (("trend", 0.25), ("momentum", 0.20), ("structure", 0.20), ("volume", 0.15),
                   ("volatility", 0.10), ("higher_timeframe", 0.10))


@dataclass(frozen=True)
class ScoringConfig(StrategyConfig):
    """Provisional, versioned research weights: one (category, weight) pair per category, summing to 1."""
    weights: tuple[tuple[str, float], ...] = DEFAULT_WEIGHTS
    required_categories: tuple[str, ...] = ("trend",)

    def validate(self) -> None:
        super().validate()
        names = [c.value for c in CATEGORIES]
        pairs = self.weights
        if not isinstance(pairs, tuple) or any(not isinstance(w, tuple) or len(w) != 2 for w in pairs) \
                or [w[0] for w in pairs] != names:
            raise InvalidConfig("weights must be one (category, weight) pair per category, in the standard order")
        total = math.fsum(check_weight(w, f"weight {c}") for c, w in self.weights)
        if abs(total - 1.0) > 1e-9:
            raise InvalidConfig("category weights must sum to 1")
        req = self.required_categories
        if not isinstance(req, tuple) or len(set(req)) != len(req) or any(type(r) is not str or r not in names
                                                                          for r in req):
            raise InvalidConfig("required_categories must be a tuple of distinct known categories")

    def weight(self, category: EvidenceCategory) -> float:
        return dict(self.weights)[category.value]


@dataclass(frozen=True)
class CategoryContribution:
    category: EvidenceCategory
    weight: float
    supports: int
    contradicts: int
    neutral: int
    fraction: float
    contribution: float
    missing: bool


@dataclass(frozen=True)
class ScoreResult:
    score: float | None  # None when a required category is missing
    contributions: tuple[CategoryContribution, ...]  # one per category, standard order
    missing_categories: tuple[EvidenceCategory, ...]
    missing_required: tuple[EvidenceCategory, ...]
    config_hash: str
    label: str = CONFIDENCE_LABEL

    @property
    def available(self) -> bool:
        return self.score is not None


def evidence_key(e: Evidence) -> tuple[str, str, str, int]:
    return e.category.value, e.name, e.source_timeframe.value, e.source_candle_open_ms


def sort_evidence(evidence: Iterable[Evidence]) -> tuple[Evidence, ...]:
    return tuple(sorted(evidence, key=lambda e: (*evidence_key(e), e.stance.value)))


def validate_evidence(evidence: Iterable[Evidence], decision_time_ms: int) -> tuple[Evidence, ...]:
    if isinstance(decision_time_ms, bool) or not isinstance(decision_time_ms, int) or decision_time_ms < 0:
        raise InvalidSignal("decision_time_ms must be a non-negative integer")
    items = tuple(evidence)
    seen: set[tuple[str, str, str, int]] = set()
    for e in items:
        if not isinstance(e, Evidence):
            raise InvalidSignal("evidence must be Evidence records")
        if e.available_at_ms > decision_time_ms:
            raise InvalidSignal(f"evidence {e.name} is not available at the decision time")
        key = evidence_key(e)
        if key in seen:
            raise InvalidSignal(f"duplicate evidence identity {key}")  # includes a contradicting duplicate
        seen.add(key)
    return sort_evidence(items)


def score_evidence(config: ScoringConfig, evidence: Iterable[Evidence], decision_time_ms: int) -> ScoreResult:
    items = validate_evidence(evidence, decision_time_ms)
    contributions: list[CategoryContribution] = []
    for cat in CATEGORIES:
        mine = [e for e in items if e.category is cat]
        s = sum(e.stance is Stance.SUPPORTS for e in mine)
        c = sum(e.stance is Stance.CONTRADICTS for e in mine)
        fraction = s / (s + c) if s + c else 0.0
        weight = config.weight(cat)
        contributions.append(CategoryContribution(cat, weight, s, c, len(mine) - s - c, fraction, weight * fraction,
                                                  not mine))
    missing = tuple(c.category for c in contributions if c.missing)
    missing_required = tuple(c for c in missing if c.value in config.required_categories)
    score = None if missing_required else min(1.0, max(0.0, math.fsum(c.contribution for c in contributions)))
    return ScoreResult(score, tuple(contributions), missing, missing_required, config.config_hash)


def map_regime(trend: Trend | None, volatility: VolRegime | None) -> Regime:
    if trend is None or volatility is None or trend is Trend.UNDEFINED or volatility is VolRegime.UNDEFINED:
        return Regime.UNKNOWN
    if trend is Trend.UP:
        return Regime.STRONG_UPTREND if volatility is VolRegime.EXPANSION else Regime.WEAK_UPTREND
    if trend is Trend.DOWN:
        return Regime.STRONG_DOWNTREND if volatility is VolRegime.EXPANSION else Regime.WEAK_DOWNTREND
    if volatility is VolRegime.CONTRACTION:
        return Regime.LOW_VOLATILITY
    return Regime.VOLATILITY_EXPANSION if volatility is VolRegime.EXPANSION else Regime.SIDEWAYS
