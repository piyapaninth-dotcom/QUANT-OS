"""Immutable run records (M6-S6). Offline; records live in memory or as JSON text, nothing is written to a database.

A record is one canonical JSON string (`content`: inputs, assumptions and both periods' results, kept apart) plus its
SHA-256. `record_split_run` runs the evaluation itself, so a record cannot describe other inputs than the ones used.
`created_at` is metadata and is NOT part of the fingerprint: identical runs give identical fingerprints and run ids.

The hash detects accidental or careless changes. It is not a signature: someone who rewrites the content AND the hash
is not detected. "verified" means the accounting reconciled on complete data; it says nothing about profitability.
"""
import hashlib
import json
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

from tradeplat.backtest.adapter import ADAPTER_VERSION, BacktestMarket
from tradeplat.backtest.clock import to_utc
from tradeplat.backtest.dataset import DATASET_VERSION, DatasetSnapshot
from tradeplat.backtest.metrics import METRICS_VERSION
from tradeplat.backtest.runner import RUNNER_VERSION
from tradeplat.backtest.split import SPLIT_VERSION, BacktestSplit, PeriodResult, evaluate_split
from tradeplat.core.config import RiskConfig
from tradeplat.paper.exchange import PaperExchange
from tradeplat.paper.numeric import NumericPolicy
from tradeplat.strategies.base import BaseStrategy
from tradeplat.strategies.canonical import canonical_json
from tradeplat.strategies.config import StrategyConfig

RECORD_VERSION = 2
_PERIODS = ("in_sample", "out_of_sample")
_KEYS = frozenset({"versions", "dataset", "split", "strategy", "assumptions", "random_seed", *_PERIODS})
_PERIOD_KEYS = frozenset({"dataset_fingerprint", "run", "scored_bars", "trade_pnl", "completed_trades", "metrics",
                          "metrics_available", "open_position", "pending_orders", "unready_decisions", "unready"})
_FLAGS = ("reconcile_issues", "complete", "integrity_blocked")


class RecordError(ValueError):
    """The record is malformed or does not match its fingerprint."""


def _digest(content: str) -> str:
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class BacktestRunRecord:
    content: str
    fingerprint: str
    created_at: datetime

    def __post_init__(self) -> None:
        to_utc(self.created_at)  # refuses a naive time
        if _digest(self.content) != self.fingerprint:
            raise RecordError("the content does not match the fingerprint")
        try:
            d = json.loads(self.content)
            ok = (set(d) == _KEYS and d["versions"]["record"] == RECORD_VERSION
                  and json.dumps(d, sort_keys=True, separators=(",", ":"), ensure_ascii=True) == self.content
                  and all(set(d[p]) == _PERIOD_KEYS and all(k in d[p]["run"] for k in _FLAGS) for p in _PERIODS))
        except (ValueError, TypeError, KeyError):
            ok = False
        if not ok:
            raise RecordError("malformed or incomplete record")

    @property
    def run_id(self) -> str:
        return "run-" + self.fingerprint[:32]

    def data(self) -> dict[str, Any]:
        """A fresh copy every call. Decimals are {"d": text}, floats {"f": text}."""
        d: dict[str, Any] = json.loads(self.content)
        return d

    @property
    def accounting_ok(self) -> bool:
        d = self.data()
        return all(not d[p]["run"]["reconcile_issues"] and not d[p]["run"]["integrity_blocked"] for p in _PERIODS)

    @property
    def data_complete(self) -> bool:
        d = self.data()
        return all(d[p]["run"]["complete"] is True for p in _PERIODS)

    @property
    def verified(self) -> bool:  # derived from the raw findings, never from a stored verdict
        return self.accounting_ok and self.data_complete

    @property
    def metrics_available(self) -> bool:
        d = self.data()
        return all(d[p]["metrics"] is not None for p in _PERIODS)

    def to_json(self) -> str:
        return json.dumps({"content": self.content, "fingerprint": self.fingerprint,
                           "created_at": self.created_at.isoformat()})

    @classmethod
    def from_json(cls, text: str) -> BacktestRunRecord:
        try:
            d = json.loads(text)
            return cls(d["content"], d["fingerprint"], datetime.fromisoformat(d["created_at"]))
        except RecordError:
            raise
        except (ValueError, TypeError, KeyError, AttributeError):
            raise RecordError("malformed record") from None


def _period(p: PeriodResult) -> dict[str, Any]:
    run = asdict(p.run)
    del run["settle_margin"], run["dataset_fingerprint"]  # recorded once each, elsewhere
    return {"dataset_fingerprint": p.dataset_fingerprint, "run": run, "scored_bars": p.scored_bars,
            "trade_pnl": p.trade_pnl, "completed_trades": len(p.trade_pnl),
            "metrics": None if p.metrics is None else asdict(p.metrics), "metrics_available": p.metrics is not None,
            "open_position": p.open_position, "pending_orders": p.pending_orders,
            "unready_decisions": len(p.unready), "unready": [(t.isoformat(), names) for t, names in p.unready]}


def assumptions(*, market: BacktestMarket, cfg: RiskConfig, initial_cash: Decimal, policy: NumericPolicy,
                settle_margin: timedelta) -> dict[str, Any]:
    return {"assumed_spread_bps": market.spread_bps, "slippage_bps": cfg.slippage_bps,
            "taker_fee_rate": cfg.taker_fee_rate, "participation": PaperExchange.participation,
            "settle_margin_us": settle_margin // timedelta(microseconds=1), "initial_cash": initial_cash,
            "symbol_rules": market.rules.model_dump(), "risk_config_sha256": cfg.sha256,
            "policy_fingerprint": policy.fingerprint}


def record_split_run(dataset: DatasetSnapshot, split: BacktestSplit, *, strategy: BaseStrategy, config: StrategyConfig,
                     market: BacktestMarket, cfg: RiskConfig, initial_cash: Decimal, policy: NumericPolicy,
                     created_at: datetime, settle_margin: timedelta = timedelta(0)) -> BacktestRunRecord:
    r = evaluate_split(dataset, split, strategy=strategy, config=config, market=market, cfg=cfg,
                       initial_cash=initial_cash, policy=policy, settle_margin=settle_margin)
    m = dataset.manifest
    content = canonical_json({
        "versions": {"record": RECORD_VERSION, "dataset": DATASET_VERSION, "split": SPLIT_VERSION,
                     "runner": RUNNER_VERSION, "metrics": METRICS_VERSION, "adapter": ADAPTER_VERSION},
        "dataset": {"fingerprint": dataset.fingerprint, "source": m.source, "label": m.label, "timeframe": m.timeframe,
                    "symbols": m.symbols, "first_open": m.first_open.isoformat(),
                    "last_close": m.last_close.isoformat(), "bar_count": m.bar_count},
        "split": {"fingerprint": split.fingerprint, "method": split.method, "boundary": split.boundary.isoformat(),
                  "warmup_bars": split.warmup_bars, "in_sample": [t.isoformat() for t in split.in_sample],
                  "out_of_sample": [t.isoformat() for t in split.out_of_sample]},
        "strategy": {"id": r.strategy_id, "version": r.strategy_version, "config_hash": r.config_hash,
                     "config": asdict(config)},
        "assumptions": assumptions(market=market, cfg=cfg, initial_cash=initial_cash, policy=policy,
                                   settle_margin=settle_margin),
        "random_seed": None,  # nothing here is random
        "in_sample": _period(r.in_sample),
        "out_of_sample": _period(r.out_of_sample),
    })
    return BacktestRunRecord(content, _digest(content), created_at)
