"""Monte Carlo records from verified out-of-sample trades (M6-S9-C). Offline; nothing is persisted.

The source is one record: a split run (its out-of-sample period) or a walk-forward run (its test folds). It must be
`verified`; in-sample, training and validation trades are never read. Folds of one walk-forward record share data,
capital and assumptions, and their test windows must not overlap; the settings chosen may differ per fold (that is the
walk-forward procedure being resampled) and are listed. Unfinished positions are counted, never turned into trades.

Loading re-runs the sampler from the stored trades and settings, so an edited statistic is refused. Loading alone cannot
show that the stored trades came from the named source: call `verify_source` with the original source record. That in
turn trusts the source handed to it, which is checksummed, not signed.
Like the other records, the hash detects changes and is not a signature.
"""
import json
from dataclasses import asdict, dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any

from tradeplat.backtest.clock import to_utc
from tradeplat.backtest.montecarlo import MONTECARLO_VERSION, OK, MonteCarloConfig, MonteCarloError, simulate
from tradeplat.backtest.record import BacktestRunRecord, RecordError, _digest
from tradeplat.backtest.walkforward_record import WalkForwardRecord
from tradeplat.strategies.canonical import canonical_json

MONTECARLO_RECORD_VERSION = 1
SPLIT, WALKFORWARD = "split", "walkforward"
LABEL = "historical resampling experiment; not a forecast and not a probability of future profit"
LIMITATIONS = (
    "more paths add no observations: the evidence is the source trade count",
    "fixed-money P&L: no position resizing, compounding or capital limits",
    "drawdown is measured at trade closes, not within a trade",
    "iid ignores dependence between trades; block keeps it only within a block and a fold",
    "unfinished positions are not trades and are left out",
    "do not tune or select a strategy on these results",
)
_KEYS = frozenset({"versions", "source", "folds", "sampling", "result", "label", "limitations"})


class SourceError(ValueError):
    """The source record cannot be resampled. `code`: unsupported_source, unverified_source, overlapping_folds,
    source_mismatch."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def _fold(index: int, config_hash: str, first: str, last: str, period: dict[str, Any]) -> dict[str, Any]:
    return {"index": index, "config_hash": config_hash, "first_close": first, "last_close": last,
            "trade_pnl": period["trade_pnl"], "trade_count": len(period["trade_pnl"]),
            "open_position": period["open_position"], "pending_orders": period["pending_orders"]}


def _extract(source: BacktestRunRecord) -> tuple[str, list[dict[str, Any]]]:
    if type(source) not in (BacktestRunRecord, WalkForwardRecord):
        raise SourceError("unsupported_source")
    if not source.verified:
        raise SourceError("unverified_source")
    d = source.data()
    if type(source) is BacktestRunRecord:
        first, last = d["split"]["out_of_sample"]
        return SPLIT, [_fold(0, d["strategy"]["config_hash"], first, last, d["out_of_sample"])]
    folds, stop = [], 0
    for f in d["folds"]:
        segment = f["segments"]["test"]
        if segment["start"] < stop:
            raise SourceError("overlapping_folds")
        stop = segment["stop"]
        folds.append(_fold(f["index"], f["test"]["config_hash"], segment["first_close"], segment["last_close"],
                           f["test"]["period"]))
    return WALKFORWARD, folds


def _result(folds: list[dict[str, Any]], capital: str, source_fingerprint: str,
            config: MonteCarloConfig) -> dict[str, Any]:
    r = simulate([[Decimal(x["d"]) for x in f["trade_pnl"]] for f in folds], Decimal(capital), source_fingerprint,
                 config)
    return {"status": r.status, "source_trades": r.source_trades, "fold_trades": r.fold_trades,
            "degenerate_blocks": r.degenerate_blocks, "observations": len(r.paths),
            "net_return": None if r.net_return is None else asdict(r.net_return),
            "trade_close_drawdown": None if r.trade_close_drawdown is None else asdict(r.trade_close_drawdown),
            "loss_paths": r.loss_paths, "ruin_paths": r.ruin_paths}


@dataclass(frozen=True)
class MonteCarloRecord(BacktestRunRecord):
    def __post_init__(self) -> None:
        to_utc(self.created_at)
        if _digest(self.content) != self.fingerprint:
            raise RecordError("the content does not match the fingerprint")
        try:
            d = json.loads(self.content)
            ok = (set(d) == _KEYS and d["versions"] == {"record": MONTECARLO_RECORD_VERSION,
                                                        "montecarlo": MONTECARLO_VERSION}
                  and d["label"] == LABEL and d["limitations"] == list(LIMITATIONS)
                  and json.dumps(d, sort_keys=True, separators=(",", ":"), ensure_ascii=True) == self.content
                  and json.loads(canonical_json(_result(d["folds"], d["source"]["initial_cash"]["d"],
                                                        d["source"]["fingerprint"],
                                                        MonteCarloConfig(**d["sampling"])))) == d["result"])
        except (ValueError, TypeError, KeyError, ArithmeticError, MonteCarloError):
            ok = False
        if not ok:
            raise RecordError("malformed or inconsistent record")

    @property
    def accounting_ok(self) -> bool:
        return self.data()["source"]["verified"] is True

    @property
    def data_complete(self) -> bool:
        return self.accounting_ok

    @property
    def metrics_available(self) -> bool:
        return bool(self.data()["result"]["status"] == OK)


def record_montecarlo(source: BacktestRunRecord, config: MonteCarloConfig, *,
                      created_at: datetime) -> MonteCarloRecord:
    kind, folds = _extract(source)
    d = source.data()
    capital = d["assumptions"]["initial_cash"]
    content = canonical_json({
        "versions": {"record": MONTECARLO_RECORD_VERSION, "montecarlo": MONTECARLO_VERSION},
        "source": {"kind": kind, "fingerprint": source.fingerprint, "verified": True, "versions": d["versions"],
                   "dataset": d["dataset"], "strategy": {k: d["strategy"][k] for k in ("id", "version")},
                   "assumptions": d["assumptions"], "initial_cash": capital},
        "folds": folds,
        "sampling": asdict(config),
        "result": _result(folds, capital["d"], source.fingerprint, config),
        "label": LABEL,
        "limitations": LIMITATIONS,
    })
    return MonteCarloRecord(content, _digest(content), created_at)


def verify_source(record: MonteCarloRecord, source: BacktestRunRecord) -> None:
    """Rebuild the record from `source` with its own settings; any difference (source, trades, folds, assumptions,
    versions) is refused. Load `source` with its class's `from_json` so its own checks run."""
    rebuilt = record_montecarlo(source, MonteCarloConfig(**record.data()["sampling"]), created_at=record.created_at)
    if rebuilt.content != record.content:
        raise SourceError("source_mismatch")
