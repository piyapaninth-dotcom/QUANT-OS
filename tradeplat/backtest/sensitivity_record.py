"""Sensitivity aggregation and immutable records (M6-S8-D). Offline; nothing is persisted, ranked or selected.

`record_sensitivity` expands the grid and runs the evaluation itself, and keeps every requested configuration (refused
ones too), every run and every interaction. The summary is descriptive and per configuration, train and validation
kept apart: observations, what was left out and why, and min, median and max. Test (out-of-sample) bars are not used.

`verified` means the accounting reconciled on complete data and the base configuration completed everywhere. Another
configuration that failed is kept with its code, as in walk-forward records; `all_runs_completed` says whether any did.
Like the run record, the hash detects changes; it is not a signature, and nothing here says anything about profit.
"""
import json
from collections import Counter
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from fractions import Fraction
from itertools import combinations
from typing import Any

from tradeplat.backtest.adapter import ADAPTER_VERSION, BacktestMarket
from tradeplat.backtest.clock import to_utc
from tradeplat.backtest.dataset import DATASET_VERSION, DatasetSnapshot
from tradeplat.backtest.metrics import METRICS_VERSION
from tradeplat.backtest.record import BacktestRunRecord, RecordError, _digest, assumptions
from tradeplat.backtest.runner import RUNNER_VERSION
from tradeplat.backtest.selection import ELIGIBLE, SELECTION_VERSION
from tradeplat.backtest.sensitivity import (
    METRICS,
    SEGMENTS,
    SENSITIVITY_VERSION,
    SensitivityResult,
    evaluate_sensitivity,
)
from tradeplat.backtest.sensitivity_grid import (
    FULL_GRID,
    GRID_VERSION,
    VALID,
    SensitivityGrid,
    SensitivityGridConfig,
    expand,
)
from tradeplat.backtest.walkforward import WALKFORWARD_VERSION, WalkForwardConfig, make_windows
from tradeplat.backtest.walkforward_record import _evaluation, _segment
from tradeplat.core.config import RiskConfig
from tradeplat.paper.fills import exact_decimal
from tradeplat.paper.numeric import NumericPolicy
from tradeplat.strategies.base import BaseStrategy
from tradeplat.strategies.canonical import canonical_json

SENSITIVITY_RECORD_VERSION = 1
WARNING = ("Exploratory only: these results reuse the validation bars that selection reads. After changing the "
           "parameter grid because of them, they are not independent evidence, and neither is any later result on "
           "the same data.")
_KEYS = frozenset({"versions", "dataset", "strategy", "grid", "configs", "window_config", "folds", "evaluations",
                   "interaction_terms", "interactions", "summary", "assumptions", "random_seed", "warning"})


def _stats(values: Sequence[Decimal | int | None]) -> dict[str, Any]:
    v = sorted(Fraction(x) for x in values if x is not None)
    n = len(v)
    return {"observations": n, "excluded": len(values) - n,
            "min": exact_decimal(v[0]) if n else None,
            "median": exact_decimal((v[(n - 1) // 2] + v[n // 2]) / 2) if n else None,
            "max": exact_decimal(v[-1]) if n else None}


def _summary(r: SensitivityResult) -> dict[str, Any]:
    base = {(c.fold, c.segment): c.net_return for c in r.cells if c.config == r.grid.base_fingerprint}
    configs: dict[str, Any] = {}
    for e in r.grid.entries:
        configs[e.fingerprint] = {}
        for segment in SEGMENTS:
            cells = [c for c in r.cells if c.config == e.fingerprint and c.segment == segment]
            pairs = [(c.net_return, base[c.fold, segment]) for c in cells]
            configs[e.fingerprint][segment] = {
                "runs": len(cells),
                "codes": Counter(c.evaluation.code for c in cells),
                "net_return_sign_differs_from_base": sum(
                    (a > 0) - (a < 0) != (b > 0) - (b < 0) for a, b in pairs if a is not None and b is not None),
                **{name: _stats([getattr(c, name) for c in cells])
                   for metric in METRICS for name in (metric, f"{metric}_vs_base")}}
    terms: dict[tuple[str, str, str], list[Decimal | None]] = {}
    for i in r.interactions:
        terms.setdefault((i.metric, i.segment, canonical_json([i.first, i.second])), []).append(i.value)
    return {"configs": configs,
            "interactions": [{"metric": m, "segment": s, "term": json.loads(t), **_stats(v)}
                             for (m, s, t), v in terms.items()]}


def _terms(grid: SensitivityGrid) -> list[Any]:
    """The interactions a full grid must report, derived from the grid alone."""
    if grid.mode != FULL_GRID:
        return []
    base = grid.entries[0].config
    return [[(p, a), (q, b)] for (p, ps), (q, qs) in combinations(grid.parameters, 2)
            for a in dict.fromkeys(v for v in ps if v != getattr(base, p))
            for b in dict.fromkeys(v for v in qs if v != getattr(base, q))]


def _complete(d: dict[str, Any]) -> bool:
    """Nothing missing, repeated or out of order."""
    ids = [c["fingerprint"] for c in d["configs"]]
    folds = range(len(d["folds"]))
    runs = [(c["fingerprint"], f, s) for f in folds for s in SEGMENTS for c in d["configs"] if c["code"] == VALID]
    terms = [(m, f, s, *t) for t in d["interaction_terms"] for f in folds for s in SEGMENTS for m in METRICS]
    return (len(folds) > 0 and len(set(ids)) == len(ids) and ids[:1] == [d["grid"]["base_fingerprint"]]
            and len(ids) == d["grid"]["unique"]
            and sum(len(c["requested_as"]) for c in d["configs"]) == d["grid"]["requested"]
            and [f["index"] for f in d["folds"]] == list(folds)
            and all(set(f["segments"]) == set(SEGMENTS) for f in d["folds"])
            and [(e["config"], e["fold"], e["segment"]) for e in d["evaluations"]] == runs
            and [(i["metric"], i["fold"], i["segment"], i["first"], i["second"]) for i in d["interactions"]] == terms
            and set(d["summary"]["configs"]) == set(ids))


@dataclass(frozen=True)
class SensitivityRecord(BacktestRunRecord):
    def __post_init__(self) -> None:
        to_utc(self.created_at)
        if _digest(self.content) != self.fingerprint:
            raise RecordError("the content does not match the fingerprint")
        try:
            d = json.loads(self.content)
            ok = (set(d) == _KEYS and d["versions"]["record"] == SENSITIVITY_RECORD_VERSION
                  and d["warning"] == WARNING
                  and json.dumps(d, sort_keys=True, separators=(",", ":"), ensure_ascii=True) == self.content
                  and _complete(d))
        except (ValueError, TypeError, KeyError):
            ok = False
        if not ok:
            raise RecordError("malformed or incomplete record")

    def _periods(self) -> list[dict[str, Any]]:
        return [e["run"]["period"] for e in self.data()["evaluations"] if e["run"]["period"] is not None]

    @property
    def accounting_ok(self) -> bool:
        return all(not p["run"]["reconcile_issues"] and not p["run"]["integrity_blocked"] for p in self._periods())

    @property
    def data_complete(self) -> bool:
        return all(p["run"]["complete"] is True for p in self._periods())

    @property
    def base_completed(self) -> bool:
        d = self.data()
        return all(e["run"]["code"] == ELIGIBLE for e in d["evaluations"]
                   if e["config"] == d["grid"]["base_fingerprint"])

    @property
    def all_runs_completed(self) -> bool:
        return all(e["run"]["code"] == ELIGIBLE for e in self.data()["evaluations"])

    @property
    def verified(self) -> bool:
        return self.accounting_ok and self.data_complete and self.base_completed

    @property
    def metrics_available(self) -> bool:
        return all(e["net_return"] is not None for e in self.data()["evaluations"])


def record_sensitivity(dataset: DatasetSnapshot, window_config: WalkForwardConfig, grid_config: SensitivityGridConfig,
                       *, strategy: BaseStrategy, market: BacktestMarket, cfg: RiskConfig, initial_cash: Decimal,
                       policy: NumericPolicy, created_at: datetime,
                       settle_margin: timedelta = timedelta(0)) -> SensitivityRecord:
    grid = expand(grid_config, strategy)
    r = evaluate_sensitivity(dataset, window_config, grid, strategy=strategy, market=market, cfg=cfg,
                             initial_cash=initial_cash, policy=policy, settle_margin=settle_margin)
    m = dataset.manifest
    content = canonical_json({
        "versions": {"record": SENSITIVITY_RECORD_VERSION, "sensitivity": SENSITIVITY_VERSION, "grid": GRID_VERSION,
                     "walkforward": WALKFORWARD_VERSION, "selection": SELECTION_VERSION, "dataset": DATASET_VERSION,
                     "runner": RUNNER_VERSION, "metrics": METRICS_VERSION, "adapter": ADAPTER_VERSION},
        "dataset": {"fingerprint": dataset.fingerprint, "source": m.source, "label": m.label, "timeframe": m.timeframe,
                    "symbols": m.symbols, "first_open": m.first_open.isoformat(),
                    "last_close": m.last_close.isoformat(), "bar_count": m.bar_count},
        "strategy": {"id": strategy.strategy_id, "version": strategy.strategy_version},
        "grid": {"fingerprint": grid.fingerprint, "base_fingerprint": grid.base_fingerprint, "mode": grid.mode,
                 "parameters": grid.parameters, "max_configs": grid.max_configs, "requested": grid.requested,
                 "unique": len(grid.entries)},
        "configs": [{"fingerprint": e.fingerprint, "code": e.code, "error": e.error, "requested_as": e.requested_as,
                     "config": None if e.config is None else asdict(e.config)} for e in grid.entries],
        "window_config": asdict(window_config),
        # no window fingerprint: it covers the test segment, and the dataset fingerprint already identifies the data
        "folds": [{"index": w.index, "segments": {n: _segment(getattr(w, n)) for n in SEGMENTS}}
                  for w in make_windows(dataset, window_config).folds],
        "evaluations": [{"config": c.config, "fold": c.fold, "segment": c.segment, "run": _evaluation(c.evaluation),
                         **{name: getattr(c, name) for metric in METRICS for name in (metric, f"{metric}_vs_base")}}
                        for c in r.cells],
        "interaction_terms": _terms(grid),
        "interactions": [asdict(i) for i in r.interactions],
        "summary": _summary(r),
        "assumptions": assumptions(market=market, cfg=cfg, initial_cash=initial_cash, policy=policy,
                                   settle_margin=settle_margin),
        "random_seed": None,
        "warning": WARNING,
    })
    return SensitivityRecord(content, _digest(content), created_at)
