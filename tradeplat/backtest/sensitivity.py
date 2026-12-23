"""Parameter-sensitivity evaluation (M6-S8-C). Offline and descriptive: it ranks, selects and recommends nothing.

Every valid configuration of a grid runs on the training and validation segments of every walk-forward fold, each run
with a fresh exchange. Test (out-of-sample) bars are never passed to any run. Refused configurations stay in the grid
and are not run. A value is present only for a completed run (code `eligible`; a run with few or no trades counts);
differences against the base use the same fold and segment, and are None when either side is missing.

Interaction (full grid only), per parameter pair and value pair, others at the base:
    (M_AB - M_A) - (M_B - M_base)
It needs the single-change configurations to be in the grid, so list the base value among a parameter's values;
otherwise the entry says `missing_config`. All differences are exact.

These results reuse the validation bars that selection also reads: they are exploratory and are not independent
out-of-sample evidence.
"""
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal
from fractions import Fraction
from itertools import combinations
from typing import Any

from tradeplat.backtest.adapter import BacktestMarket
from tradeplat.backtest.dataset import DatasetSnapshot
from tradeplat.backtest.selection import ELIGIBLE, Evaluation, evaluate_segment
from tradeplat.backtest.sensitivity_grid import FULL_GRID, VALID, Changes, SensitivityGrid
from tradeplat.backtest.walkforward import WalkForwardConfig, make_windows
from tradeplat.core.config import RiskConfig
from tradeplat.paper.fills import exact_decimal
from tradeplat.paper.numeric import NumericPolicy
from tradeplat.strategies.base import BaseStrategy

SENSITIVITY_VERSION = 1
SEGMENTS = ("train", "validation")  # never "test"
METRICS = ("net_return", "max_drawdown", "trades")
OK, MISSING_CONFIG, UNAVAILABLE = "ok", "missing_config", "unavailable"


@dataclass(frozen=True)
class Cell:
    config: str  # fingerprint
    fold: int
    segment: str
    evaluation: Evaluation  # code, error, run, trades and unready decisions
    net_return: Decimal | None
    max_drawdown: Decimal | None
    trades: int | None
    net_return_vs_base: Decimal | None
    max_drawdown_vs_base: Decimal | None
    trades_vs_base: int | None


@dataclass(frozen=True)
class Interaction:
    metric: str
    fold: int
    segment: str
    first: tuple[str, object]  # (parameter, value)
    second: tuple[str, object]
    code: str
    value: Decimal | None


@dataclass(frozen=True)
class SensitivityResult:
    grid: SensitivityGrid
    dataset_fingerprint: str
    window_config: WalkForwardConfig
    folds: int
    cells: tuple[Cell, ...]
    interactions: tuple[Interaction, ...]
    risk_config_sha256: str
    policy_fingerprint: str
    assumed_spread_bps: Decimal
    settle_margin: timedelta

    @property
    def runs_attempted(self) -> int:
        return len(self.cells)


def _values(e: Evaluation) -> tuple[Decimal | None, Decimal | None, int | None]:
    if e.code != ELIGIBLE or e.period is None or e.period.metrics is None:
        return None, None, None
    return e.period.metrics.net_return, e.period.metrics.max_drawdown, len(e.period.trade_pnl)


def _minus(a: Decimal | None, b: Decimal | None) -> Decimal | None:
    return None if a is None or b is None else exact_decimal(Fraction(a) - Fraction(b))


def _find(grid: SensitivityGrid, where: dict[Changes, str], base: dict[str, Any],
          changes: dict[str, Any]) -> str | None:
    """The fingerprint of base + changes, or None when the grid does not contain it. A full-grid request names every
    parameter, unchanged ones carrying the base value."""
    full = base | changes
    return where.get(tuple((n, full[n]) for n, _ in grid.parameters))


def _interactions(grid: SensitivityGrid, cells: tuple[Cell, ...], folds: int) -> tuple[Interaction, ...]:
    if grid.mode != FULL_GRID:
        return ()
    # which fingerprint each requested change set became; dict lookup compares by value, so 50 finds 50.0
    where = {changes: e.fingerprint for e in grid.entries for changes in e.requested_as}
    base = {n: getattr(grid.entries[0].config, n) for n, _ in grid.parameters}
    by_key = {(c.config, c.fold, c.segment): c for c in cells}
    out: list[Interaction] = []
    for (p, p_values), (q, q_values) in combinations(grid.parameters, 2):
        for a in dict.fromkeys(v for v in p_values if v != base[p]):
            for b in dict.fromkeys(v for v in q_values if v != base[q]):
                keys = [_find(grid, where, base, changes) for changes in ({p: a, q: b}, {p: a}, {q: b})]
                keys.append(grid.base_fingerprint)
                for fold in range(folds):
                    for segment in SEGMENTS:
                        found = [by_key.get((k, fold, segment)) if k else None for k in keys]
                        for metric in METRICS:
                            code, value = MISSING_CONFIG, None
                            if None not in keys:
                                ab, ao, ob, oo = (None if c is None else getattr(c, metric) for c in found)
                                code = UNAVAILABLE
                                if ab is not None and ao is not None and ob is not None and oo is not None:
                                    code = OK
                                    value = exact_decimal((Fraction(ab) - Fraction(ao)) - (Fraction(ob) - Fraction(oo)))
                            out.append(Interaction(metric, fold, segment, (p, a), (q, b), code, value))
    return tuple(out)


def evaluate_sensitivity(dataset: DatasetSnapshot, window_config: WalkForwardConfig, grid: SensitivityGrid, *,
                         strategy: BaseStrategy, market: BacktestMarket, cfg: RiskConfig, initial_cash: Decimal,
                         policy: NumericPolicy, settle_margin: timedelta = timedelta(0)) -> SensitivityResult:
    if dataset.manifest.symbols != (market.symbol,):
        raise ValueError("one symbol, the market's, per sensitivity evaluation")
    windows = make_windows(dataset, window_config)
    batches = list(dataset.batches())
    valid = [(e.fingerprint, e.config) for e in grid.entries if e.code == VALID and e.config is not None]
    if not valid or valid[0][0] != grid.base_fingerprint:
        raise ValueError("the grid must start with its valid base configuration")
    cells: list[Cell] = []
    for w in windows.folds:
        for name in SEGMENTS:
            seg = getattr(w, name)
            part = batches[seg.warmup_start:seg.stop]
            base: tuple[Decimal | None, Decimal | None, int | None] | None = None
            for fingerprint, config in valid:
                e = evaluate_segment(f"fold {w.index} {name}", dataset, part, seg.start - seg.warmup_start,
                                     config, "net_return", 0, strategy=strategy, market=market, cfg=cfg,
                                     initial_cash=initial_cash, policy=policy, settle_margin=settle_margin)
                net, dd, trades = _values(e)
                base = base or (net, dd, trades)
                cells.append(Cell(fingerprint, w.index, name, e, net, dd, trades, _minus(net, base[0]),
                                  _minus(dd, base[1]),
                                  None if trades is None or base[2] is None else trades - base[2]))
    out = tuple(cells)
    return SensitivityResult(grid, dataset.fingerprint, window_config, len(windows.folds), out,
                             _interactions(grid, out, len(windows.folds)), cfg.sha256, policy.fingerprint,
                             market.spread_bps, settle_margin)
