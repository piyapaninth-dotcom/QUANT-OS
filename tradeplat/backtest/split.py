"""Chronological in-sample / out-of-sample evaluation (M6-S5). Offline; nothing is shuffled, fitted or optimized.

Bars closing at or before `boundary` are in-sample, later bars are out-of-sample. Each period is its own run: a fresh
exchange, a fresh decider, the same frozen config. `warmup_bars` batches only initialize indicators (the strategy is
not asked, so nothing can trade): in-sample they are its own first batches, out-of-sample they are the last in-sample
batches. Scored bars never overlap, and metrics cover scored bars only.

Nothing carries across the boundary. A position or resting order left at the end of a period is not force-closed: the
position is valued at the last close and both are reported. Trade P&L is per flat-to-flat round trip, NET of fees and
slippage, read from the ledger; an unfinished round trip is not a trade. `assumed_spread_bps` is the caller's
assumption, not observed bid/ask data. Results describe past behaviour of the software; they predict nothing.
"""
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from fractions import Fraction

from tradeplat.backtest.adapter import BacktestMarket, make_decider
from tradeplat.backtest.clock import to_utc
from tradeplat.backtest.dataset import DatasetError, DatasetSnapshot
from tradeplat.backtest.feed import View
from tradeplat.backtest.metrics import Execution, Metrics, add_execution, compute
from tradeplat.backtest.runner import Intent, RunResult, run_backtest
from tradeplat.core.config import RiskConfig
from tradeplat.core.timeframes import Timeframe
from tradeplat.paper.exchange import LIVE, PaperExchange
from tradeplat.paper.fills import Bar, Side, exact_decimal, fill_price
from tradeplat.paper.ledger import CASH
from tradeplat.paper.numeric import NumericPolicy
from tradeplat.strategies.base import BaseStrategy
from tradeplat.strategies.canonical import sha256_hex
from tradeplat.strategies.config import StrategyConfig

SPLIT_VERSION = 1
METHOD = "chronological_holdout"
_MIN_SCORED = 2  # a mechanical floor for the statistics, not a meaningful sample size


@dataclass(frozen=True)
class BacktestSplit:
    dataset_fingerprint: str
    method: str
    boundary: datetime  # UTC; in-sample closes <= boundary < out-of-sample closes
    warmup_bars: int
    in_sample: tuple[datetime, datetime]  # first and last close of the SCORED bars
    out_of_sample: tuple[datetime, datetime]

    @property
    def fingerprint(self) -> str:
        return sha256_hex({"v": SPLIT_VERSION, "dataset": self.dataset_fingerprint, "method": self.method,
                           "boundary": self.boundary.isoformat(), "warmup_bars": self.warmup_bars,
                           "in_sample": [t.isoformat() for t in self.in_sample],
                           "out_of_sample": [t.isoformat() for t in self.out_of_sample]})


@dataclass(frozen=True)
class PeriodResult:
    dataset_fingerprint: str  # of this period's bars, warm-up included
    run: RunResult
    scored_bars: int
    trade_pnl: tuple[Decimal, ...]  # NET, one per closed round trip
    metrics: Metrics | None  # None when the run is failed or incomplete
    open_position: bool
    pending_orders: int  # live entry (buy) orders at the end
    unready: tuple[tuple[datetime, tuple[str, ...]], ...] = ()  # scored bars it could not decide, and why

    @property
    def status(self) -> str:
        return self.run.status


@dataclass(frozen=True)
class SplitResult:
    split: BacktestSplit
    strategy_id: str
    strategy_version: str
    config_hash: str
    assumed_spread_bps: Decimal
    settle_margin: timedelta
    in_sample: PeriodResult
    out_of_sample: PeriodResult


def make_split(dataset: DatasetSnapshot, boundary: datetime, warmup_bars: int) -> BacktestSplit:
    if dataset.gaps:
        raise DatasetError("a split needs a dataset without gaps")
    if type(warmup_bars) is not int or warmup_bars < 0:
        raise ValueError("warmup_bars must be a non-negative int")
    boundary = to_utc(boundary)
    closes = [batch[0].close_time for batch in dataset.batches()]
    inside = [t for t in closes if t <= boundary]
    outside = closes[len(inside):]
    if len(inside) < warmup_bars + _MIN_SCORED or len(outside) < _MIN_SCORED:
        raise DatasetError("not enough bars on one side of the boundary")
    return BacktestSplit(dataset.fingerprint, METHOD, boundary, warmup_bars, (inside[warmup_bars], inside[-1]),
                         (outside[0], outside[-1]))


def _round_trips(exchange: PaperExchange) -> tuple[list[Decimal], list[int]]:
    """NET P&L and holding seconds of each finished flat-to-flat round trip."""
    cash = {e.entry_id: sum((Fraction(x.debit) - Fraction(x.credit) for x in e.lines if x.account == CASH), Fraction(0))
            for e in exchange.ledger.entries}
    out: list[Decimal] = []
    holding: list[int] = []
    qty, pnl = Fraction(0), Fraction(0)
    opened: datetime | None = None
    for f in exchange.fills:  # one symbol, long-only
        opened = opened or f.at
        qty += Fraction(f.qty) if f.side is Side.BUY else -Fraction(f.qty)
        pnl += cash[f.fill_id]
        if qty == 0:
            out.append(exact_decimal(pnl))
            holding.append((f.at - opened) // timedelta(seconds=1))
            pnl, opened = Fraction(0), None
    return out, holding


def _executions(exchange: PaperExchange, bars: Sequence[Bar]) -> list[Execution]:
    by_close = {b.close_time: b for b in bars}  # a fill is stamped with its bar's close
    out = []
    for f in exchange.fills:
        order = exchange.orders[f.order_id]
        reference = fill_price(f.side, order.kind, order.price, by_close[f.at], Decimal(0))
        if reference is None:
            raise ValueError("a fill has no reference price")
        out.append(Execution(f.side is Side.BUY, f.qty, f.price, reference, f.fee, f.at))
    return out


def run_period(name: str, dataset: DatasetSnapshot, part: Sequence[tuple[Bar, ...]], warm: int, *,
               strategy: BaseStrategy, config: StrategyConfig, market: BacktestMarket, cfg: RiskConfig,
               initial_cash: Decimal, policy: NumericPolicy, settle_margin: timedelta = timedelta(0)) -> PeriodResult:
    """One independent run over `part` (batches of `dataset`), whose first `warm` batches cannot trade."""
    data = DatasetSnapshot.build([b for batch in part for b in batch], source=dataset.manifest.source,
                                 label=f"{dataset.manifest.label} [{name}]")
    exchange = PaperExchange(cfg, initial_cash, data.manifest.first_open, policy)
    decider = make_decider(strategy, config, market, exchange, cfg, settle_margin=settle_margin)

    def decide(view: View) -> list[Intent]:
        return decider(view) if view.batches_seen > warm else []

    run = run_backtest(data, exchange, decide, settle_margin=settle_margin)
    pnl, holding = _round_trips(exchange)
    duration_ms = Timeframe(data.manifest.timeframe).duration_ms
    metrics = None
    if run.verified:
        equity = list(run.equity[warm:])
        scored = [batch[0] for batch in data.batches()][warm:]  # one symbol per period
        metrics = add_execution(
            compute(equity, pnl, 365 * 24 * 3_600_000 // duration_ms), equity=equity, trade_pnl=pnl,
            holding_seconds=holding, executions=_executions(exchange, scored),
            closes=[(b.close_time, b.close) for b in scored], first_open=scored[0].open,
            bar_seconds=duration_ms // 1000, fee_rate=cfg.taker_fee_rate, slippage_bps=cfg.slippage_bps)
    return PeriodResult(data.fingerprint, run, len(part) - warm, tuple(pnl), metrics,
                        any(p.qty != 0 for p in exchange.positions.values()),
                        sum(o.side is Side.BUY and o.status in LIVE for o in exchange.orders.values()),
                        tuple(decider.unready))


def evaluate_split(dataset: DatasetSnapshot, split: BacktestSplit, *, strategy: BaseStrategy, config: StrategyConfig,
                   market: BacktestMarket, cfg: RiskConfig, initial_cash: Decimal, policy: NumericPolicy,
                   settle_margin: timedelta = timedelta(0)) -> SplitResult:
    if split != make_split(dataset, split.boundary, split.warmup_bars):
        raise DatasetError("the split does not belong to this dataset")
    if dataset.manifest.symbols != (market.symbol,):
        raise DatasetError("one symbol, the market's, per split evaluation")
    batches = list(dataset.batches())
    cut = sum(b[0].close_time <= split.boundary for b in batches)
    warm = split.warmup_bars

    def period(name: str, part: list[tuple[Bar, ...]]) -> PeriodResult:
        return run_period(name, dataset, part, warm, strategy=strategy, config=config, market=market, cfg=cfg,
                          initial_cash=initial_cash, policy=policy, settle_margin=settle_margin)

    return SplitResult(split, config.strategy_id, config.strategy_version, config.config_hash, market.spread_bps,
                       settle_margin, period("in-sample", batches[:cut]),
                       period("out-of-sample", batches[cut - warm:]))
