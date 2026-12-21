"""Walk-forward candidate evaluation and selection (M6-S7-C). Offline; no optimizer, no aggregation.

Per fold: every candidate runs on the training segment; the best `top_k` eligible by the train metric run on the
validation segment; the best eligible there is frozen and run ONCE on the test segment. Each run gets only its own
segment's bars (plus warm-up) and a fresh PaperExchange, so test bars cannot reach any choice.

A run is eligible only if it is verified, its indicators had enough warm-up, it completed at least `min_trades` round
trips and the metric exists. Every other outcome stays in the result with its code. No eligible candidate means
`no_selection` and the test segment is not run. Ties go to the smaller config hash, so candidate order is irrelevant.
The metric, direction, `top_k` and `min_trades` are the caller's: there are no built-in performance thresholds.
"""
import math
from collections.abc import Sequence
from dataclasses import dataclass, fields
from datetime import timedelta
from decimal import Decimal
from fractions import Fraction

from tradeplat.backtest.adapter import BacktestMarket, indicators_ready
from tradeplat.backtest.dataset import DatasetSnapshot
from tradeplat.backtest.metrics import Metrics
from tradeplat.backtest.split import PeriodResult, run_period
from tradeplat.backtest.walkforward import FoldWindow, Segment, WalkForwardConfig, make_windows
from tradeplat.core.config import RiskConfig
from tradeplat.paper.fills import Bar
from tradeplat.paper.numeric import NumericPolicy
from tradeplat.strategies.base import BaseStrategy
from tradeplat.strategies.canonical import sha256_hex
from tradeplat.strategies.config import StrategyConfig
from tradeplat.strategies.errors import StrategyError

ELIGIBLE, NOT_VERIFIED, WARMUP = "eligible", "not_verified", "insufficient_warmup"
FEW_TRADES, NO_METRIC, ERROR = "too_few_trades", "metric_unavailable", "error"
UNREADY = "indicator_unavailable"  # not one scored bar could be decided: an input was always missing
SELECTION_VERSION = 1
SELECTED, NO_SELECTION = "selected", "no_selection"
MAXIMIZE, MINIMIZE = "maximize", "minimize"
_METRICS = frozenset(f.name for f in fields(Metrics)) - {"calmar_overflow", "undefined"}  # the numeric ones


@dataclass(frozen=True)
class SelectionRule:
    train_metric: str
    train_direction: str
    validation_metric: str
    validation_direction: str
    top_k: int
    min_trades: int

    def __post_init__(self) -> None:
        if (self.train_metric not in _METRICS or self.validation_metric not in _METRICS
                or self.train_direction not in (MAXIMIZE, MINIMIZE)
                or self.validation_direction not in (MAXIMIZE, MINIMIZE)
                or type(self.top_k) is not int or self.top_k < 1
                or type(self.min_trades) is not int or self.min_trades < 0):
            raise ValueError("invalid selection rule")


@dataclass(frozen=True)
class Evaluation:
    config_hash: str
    code: str
    score: Decimal | float | None  # set only when eligible
    period: PeriodResult | None  # None when the run was refused or raised
    error: str | None = None  # the exception type name, never its message


@dataclass(frozen=True)
class FoldResult:
    window: FoldWindow
    train: tuple[Evaluation, ...]  # every candidate, in config-hash order
    train_ranking: tuple[str, ...]  # eligible hashes, best first; the first top_k went to validation
    validation: tuple[Evaluation, ...]
    validation_ranking: tuple[str, ...]
    tie_broken: bool  # the two best validation scores were equal
    selected: str | None
    test: Evaluation | None

    @property
    def status(self) -> str:
        return SELECTED if self.selected is not None else NO_SELECTION


@dataclass(frozen=True)
class WalkForwardResult:
    dataset_fingerprint: str
    window_config: WalkForwardConfig
    rule: SelectionRule
    candidates_fingerprint: str
    candidate_hashes: tuple[str, ...]
    risk_config_sha256: str
    policy_fingerprint: str
    assumed_spread_bps: Decimal
    settle_margin: timedelta
    folds: tuple[FoldResult, ...]
    unused_trailing: int


def _rank(evals: tuple[Evaluation, ...], direction: str) -> tuple[str, ...]:
    sign = -1 if direction == MAXIMIZE else 1
    ok = [(sign * Fraction(e.score), e.config_hash) for e in evals if e.score is not None]  # set only when eligible
    return tuple(h for _, h in sorted(ok))  # Fraction: exact for Decimal and float, no ambient context


def evaluate_segment(name: str, dataset: DatasetSnapshot, part: Sequence[tuple[Bar, ...]], warm: int,
                     config: StrategyConfig, metric: str, min_trades: int, *, strategy: BaseStrategy,
                     market: BacktestMarket, cfg: RiskConfig, initial_cash: Decimal, policy: NumericPolicy,
                     settle_margin: timedelta = timedelta(0)) -> Evaluation:
    """One configuration on one segment (`part`: warm-up batches plus scored ones), classified; never raises for a
    refused or failed run."""
    config_hash = config.config_hash
    first: list[Bar] = [b for batch in part[:warm + 1] for b in batch]  # all the first decision can see
    try:
        if not indicators_ready(first, config, settle_ms=settle_margin // timedelta(milliseconds=1)):
            return Evaluation(config_hash, WARMUP, None, None)
        p = run_period(name, dataset, part, warm, strategy=strategy, config=config, market=market, cfg=cfg,
                       initial_cash=initial_cash, policy=policy, settle_margin=settle_margin)
    except (ValueError, ArithmeticError, StrategyError) as exc:
        return Evaluation(config_hash, ERROR, None, None, type(exc).__name__)
    if p.metrics is None:
        return Evaluation(config_hash, NOT_VERIFIED, None, p)
    if len(p.unready) >= p.scored_bars:
        return Evaluation(config_hash, UNREADY, None, p)
    if len(p.trade_pnl) < min_trades:
        return Evaluation(config_hash, FEW_TRADES, None, p)
    score = getattr(p.metrics, metric)
    if score is None or (isinstance(score, float) and not math.isfinite(score)):
        return Evaluation(config_hash, NO_METRIC, None, p)
    return Evaluation(config_hash, ELIGIBLE, score, p)


def evaluate_walkforward(dataset: DatasetSnapshot, window_config: WalkForwardConfig, rule: SelectionRule, *,
                         strategy: BaseStrategy, candidates: list[StrategyConfig], market: BacktestMarket,
                         cfg: RiskConfig, initial_cash: Decimal, policy: NumericPolicy,
                         settle_margin: timedelta = timedelta(0)) -> WalkForwardResult:
    by_hash = {c.config_hash: c for c in candidates}
    if not candidates or len(by_hash) != len(candidates):
        raise ValueError("candidates must be a non-empty list without duplicates")
    for c in candidates:
        strategy.validate_config(c)
    if dataset.manifest.symbols != (market.symbol,):
        raise ValueError("one symbol, the market's, per walk-forward evaluation")
    hashes = tuple(sorted(by_hash))
    windows = make_windows(dataset, window_config)
    batches = list(dataset.batches())
    def evaluate(name: str, seg: Segment, config_hash: str, metric: str) -> Evaluation:
        return evaluate_segment(name, dataset, batches[seg.warmup_start:seg.stop], seg.start - seg.warmup_start,
                                by_hash[config_hash], metric, rule.min_trades, strategy=strategy, market=market,
                                cfg=cfg, initial_cash=initial_cash, policy=policy, settle_margin=settle_margin)

    folds = []
    for w in windows.folds:
        train = tuple(evaluate(f"fold {w.index} train", w.train, h, rule.train_metric) for h in hashes)
        train_ranking = _rank(train, rule.train_direction)
        validation = tuple(evaluate(f"fold {w.index} validation", w.validation, h, rule.validation_metric)
                           for h in train_ranking[:rule.top_k])
        ranking = _rank(validation, rule.validation_direction)
        scores = {e.config_hash: e.score for e in validation}
        selected = ranking[0] if ranking else None
        test = None if selected is None else evaluate(f"fold {w.index} test", w.test, selected,
                                                      rule.validation_metric)
        folds.append(FoldResult(w, train, train_ranking, validation, ranking,
                                len(ranking) > 1 and scores[ranking[0]] == scores[ranking[1]], selected, test))
    return WalkForwardResult(dataset.fingerprint, window_config, rule, sha256_hex({"candidates": list(hashes)}), hashes,
                             cfg.sha256, policy.fingerprint, market.spread_bps, settle_margin, tuple(folds),
                             windows.unused_trailing)
