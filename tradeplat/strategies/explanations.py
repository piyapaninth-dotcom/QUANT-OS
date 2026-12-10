"""Deterministic, immutable explanation of a score (M4.3).

It restates what the scorer saw: the score, each category's contribution, the supporting, contradicting and neutral
evidence in a fixed canonical order with their source timestamps, the missing categories, the invalidation conditions
and the standing limitations. It is descriptive only: it never states a win probability and never recommends an order.
"""
from collections.abc import Iterable
from dataclasses import dataclass

from tradeplat.strategies.contract import Evidence, EvidenceCategory, Stance
from tradeplat.strategies.errors import InvalidSignal
from tradeplat.strategies.scoring import (
    CONFIDENCE_LABEL,
    CategoryContribution,
    ScoreResult,
    validate_evidence,
)

STANDING_LIMITATIONS = (
    "The score is an uncalibrated research confluence value, not a probability of profit.",
    "Category weights are provisional research parameters that have not been validated on out-of-sample data.",
    "Indicators in one category are correlated; a category counts at most once.",
)


@dataclass(frozen=True)
class Explanation:
    score: float | None
    confidence_label: str
    contributions: tuple[CategoryContribution, ...]
    supporting: tuple[Evidence, ...]
    contradicting: tuple[Evidence, ...]
    neutral: tuple[Evidence, ...]
    missing_categories: tuple[EvidenceCategory, ...]
    invalidation_conditions: tuple[str, ...]
    risks: tuple[str, ...]


def build_explanation(result: ScoreResult, evidence: Iterable[Evidence], decision_time_ms: int,
                      invalidation_conditions: Iterable[str]) -> Explanation:
    items = validate_evidence(evidence, decision_time_ms)  # sorted canonically, future evidence refused
    conditions = tuple(invalidation_conditions)
    if not conditions or any(not isinstance(c, str) or not c.strip() for c in conditions):
        raise InvalidSignal("an explanation needs non-empty invalidation conditions")
    counts = {c.category: (c.supports, c.contradicts, c.neutral) for c in result.contributions}
    for cat, triple in counts.items():
        mine = [e for e in items if e.category is cat]
        if triple != (sum(e.stance is Stance.SUPPORTS for e in mine), sum(e.stance is Stance.CONTRADICTS for e in mine),
                      sum(e.stance is Stance.NEUTRAL for e in mine)):
            raise InvalidSignal("the evidence does not match the score result")
    risks = list(STANDING_LIMITATIONS)
    risks += [f"No {c.value} evidence was available; its weight was not redistributed."
              for c in result.missing_categories]
    risks += [f"{e.category.value}/{e.name} contradicts the setup: {e.explanation}"
              for e in items if e.stance is Stance.CONTRADICTS]
    return Explanation(
        score=result.score, confidence_label=CONFIDENCE_LABEL, contributions=result.contributions,
        supporting=tuple(e for e in items if e.stance is Stance.SUPPORTS),
        contradicting=tuple(e for e in items if e.stance is Stance.CONTRADICTS),
        neutral=tuple(e for e in items if e.stance is Stance.NEUTRAL),
        missing_categories=result.missing_categories, invalidation_conditions=conditions, risks=tuple(risks))
