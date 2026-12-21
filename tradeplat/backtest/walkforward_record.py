"""Walk-forward aggregation and immutable records (M6-S7-D). Offline; nothing is persisted.

`record_walkforward` runs the evaluation itself and keeps EVERY fold and candidate: rejected, failed, no_selection and
indicator-unavailable ones included. Only out-of-sample (test) results are summarised, descriptively: min, median and
max net return, with the observation count and what was left out. Folds are never stitched into one equity curve.

The record is `verified` only if every fold has a test run that completed with inputs available, and no run anywhere
has an accounting or data-completeness finding. A candidate that raised is kept with its diagnostic and is simply
ineligible. A fold with too few trades or a missing metric is classified, not failed, and its return IS summarised.
Like the run record, the hash detects changes; it is not a signature, and "verified" says nothing about profitability.
"""
import json
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from fractions import Fraction
from typing import Any

from tradeplat.backtest.adapter import ADAPTER_VERSION, BacktestMarket
from tradeplat.backtest.clock import to_utc
from tradeplat.backtest.dataset import DATASET_VERSION, DatasetSnapshot
from tradeplat.backtest.metrics import METRICS_VERSION
from tradeplat.backtest.record import BacktestRunRecord, RecordError, _digest, _period, assumptions
from tradeplat.backtest.runner import RUNNER_VERSION
from tradeplat.backtest.selection import (
    ELIGIBLE,
    ERROR,
    FEW_TRADES,
    NO_METRIC,
    NOT_VERIFIED,
    SELECTION_VERSION,
    UNREADY,
    WARMUP,
    Evaluation,
    FoldResult,
    SelectionRule,
    evaluate_walkforward,
)
from tradeplat.backtest.walkforward import WALKFORWARD_VERSION, Segment, WalkForwardConfig
from tradeplat.core.config import RiskConfig
from tradeplat.paper.fills import exact_decimal
from tradeplat.paper.numeric import NumericPolicy
from tradeplat.strategies.base import BaseStrategy
from tradeplat.strategies.canonical import canonical_json
from tradeplat.strategies.config import StrategyConfig

WALKFORWARD_RECORD_VERSION = 1
_KEYS = frozenset({"versions", "dataset", "strategy", "candidates", "candidates_fingerprint", "window_config", "rule",
                   "assumptions", "random_seed", "folds", "unused_trailing", "out_of_sample_summary"})
_COMPLETED = (ELIGIBLE, FEW_TRADES, NO_METRIC)  # test codes whose net return is real
_FOLD_KEYS = frozenset({"index", "window_fingerprint", "segments", "status", "train", "train_ranking", "validation",
                        "validation_ranking", "tie_broken", "selected", "test"})


def _evaluation(e: Evaluation) -> dict[str, Any]:
    period = None
    if e.period is not None:
        period = _period(e.period) | {"unready_decisions": len(e.period.unready),
                                      "unready": [(t.isoformat(), names) for t, names in e.period.unready]}
    return {"config_hash": e.config_hash, "code": e.code, "score": e.score, "error": e.error, "period": period}


def _segment(s: Segment) -> dict[str, Any]:
    return {k: v.isoformat() if isinstance(v, datetime) else v for k, v in asdict(s).items()}


def _fold(f: FoldResult) -> dict[str, Any]:
    w = f.window
    return {"index": w.index, "window_fingerprint": w.fingerprint,
            "segments": {n: _segment(getattr(w, n)) for n in ("train", "validation", "test")},
            "status": f.status, "train": [_evaluation(e) for e in f.train], "train_ranking": f.train_ranking,
            "validation": [_evaluation(e) for e in f.validation], "validation_ranking": f.validation_ranking,
            "tie_broken": f.tie_broken, "selected": f.selected,
            "test": None if f.test is None else _evaluation(f.test)}


def _summary(folds: tuple[FoldResult, ...]) -> dict[str, Any]:
    """Descriptive statistics of the test net returns. Every completed, reconciled test run counts, whether or not it
    met the trade minimum or had the selection metric (dropping those would favour folds that happened to trade)."""
    codes = [None if f.test is None else f.test.code for f in folds]
    returns = sorted(Fraction(f.test.period.metrics.net_return) for f in folds
                     if f.test is not None and f.test.code in _COMPLETED
                     and f.test.period is not None and f.test.period.metrics is not None)
    n = len(returns)
    median = (returns[(n - 1) // 2] + returns[n // 2]) / 2 if n else None
    return {"folds": len(folds), "eligible": codes.count(ELIGIBLE), "too_few_trades": codes.count(FEW_TRADES),
            "metric_unavailable": codes.count(NO_METRIC),
            "net_return": {"observations": n,
                           "excluded_no_selection": codes.count(None),
                           "excluded_failed_or_incomplete": len(folds) - n - codes.count(None),
                           "min": exact_decimal(returns[0]) if n else None,
                           "median": None if median is None else exact_decimal(median),
                           "max": exact_decimal(returns[-1]) if n else None}}


@dataclass(frozen=True)
class WalkForwardRecord(BacktestRunRecord):
    def __post_init__(self) -> None:
        to_utc(self.created_at)
        if _digest(self.content) != self.fingerprint:
            raise RecordError("the content does not match the fingerprint")
        try:
            d = json.loads(self.content)
            ok = (set(d) == _KEYS and d["versions"]["record"] == WALKFORWARD_RECORD_VERSION
                  and json.dumps(d, sort_keys=True, separators=(",", ":"), ensure_ascii=True) == self.content
                  and len(d["folds"]) > 0 and all(set(f) == _FOLD_KEYS for f in d["folds"])
                  and [f["index"] for f in d["folds"]] == list(range(len(d["folds"]))))  # none missing or repeated
        except (ValueError, TypeError, KeyError):
            ok = False
        if not ok:
            raise RecordError("malformed or incomplete record")

    def _runs(self) -> list[dict[str, Any]]:
        return [e for f in self.data()["folds"] for e in (*f["train"], *f["validation"], f["test"]) if e is not None]

    @property
    def accounting_ok(self) -> bool:
        return all(not e["period"]["run"]["reconcile_issues"] and not e["period"]["run"]["integrity_blocked"]
                   for e in self._runs() if e["period"] is not None)

    @property
    def data_complete(self) -> bool:
        return all(e["period"]["run"]["complete"] is True for e in self._runs() if e["period"] is not None)

    @property
    def folds_complete(self) -> bool:
        return all(f["test"] is not None and f["test"]["period"] is not None
                   and f["test"]["code"] not in (ERROR, NOT_VERIFIED, WARMUP, UNREADY) for f in self.data()["folds"])

    @property
    def verified(self) -> bool:
        return self.accounting_ok and self.data_complete and self.folds_complete

    @property
    def metrics_available(self) -> bool:
        return all(f["test"] is not None and f["test"]["period"] is not None
                   and f["test"]["period"]["metrics"] is not None for f in self.data()["folds"])


def record_walkforward(dataset: DatasetSnapshot, window_config: WalkForwardConfig, rule: SelectionRule, *,
                       strategy: BaseStrategy, candidates: list[StrategyConfig], market: BacktestMarket,
                       cfg: RiskConfig, initial_cash: Decimal, policy: NumericPolicy, created_at: datetime,
                       settle_margin: timedelta = timedelta(0)) -> WalkForwardRecord:
    r = evaluate_walkforward(dataset, window_config, rule, strategy=strategy, candidates=candidates, market=market,
                             cfg=cfg, initial_cash=initial_cash, policy=policy, settle_margin=settle_margin)
    m = dataset.manifest
    content = canonical_json({
        "versions": {"record": WALKFORWARD_RECORD_VERSION, "walkforward": WALKFORWARD_VERSION,
                     "selection": SELECTION_VERSION, "dataset": DATASET_VERSION, "runner": RUNNER_VERSION,
                     "metrics": METRICS_VERSION, "adapter": ADAPTER_VERSION},
        "dataset": {"fingerprint": dataset.fingerprint, "source": m.source, "label": m.label, "timeframe": m.timeframe,
                    "symbols": m.symbols, "first_open": m.first_open.isoformat(),
                    "last_close": m.last_close.isoformat(), "bar_count": m.bar_count},
        "strategy": {"id": strategy.strategy_id, "version": strategy.strategy_version},
        "candidates": {c.config_hash: asdict(c) for c in candidates},
        "candidates_fingerprint": r.candidates_fingerprint,
        "window_config": asdict(window_config),
        "rule": asdict(rule),
        "assumptions": assumptions(market=market, cfg=cfg, initial_cash=initial_cash, policy=policy,
                                   settle_margin=settle_margin),
        "random_seed": None,
        "folds": [_fold(f) for f in r.folds],
        "unused_trailing": r.unused_trailing,
        "out_of_sample_summary": _summary(r.folds),
    })
    return WalkForwardRecord(content, _digest(content), created_at)
