"""Backtest runner (M6-S3). Offline: drives the guarded feed through a PaperExchange; no network, no real money.

Per published batch, in this fixed order:
1. every bar of the batch goes to exchange.on_bar (orders placed earlier may fill; orders placed on THIS view cannot,
   because they do not exist yet): a decision made at view N can first trade on bar N+1;
2. the account is valued at the batch's closes and one equity point is recorded (fees and slippage are inside it);
3. the caller's `decide(view)` returns entry Intents, each submitted through exchange.submit_entry, so the risk engine
   runs before every order and a rejection is stored by the exchange. The runner has no other way to create orders.

`decide` receives only a View. It cannot reach the feed, dataset or exchange.

Timing. A bar's observation is available at close + settle_margin (the closure rule of D-014). A decision is
submitted at that time, and PaperExchange only lets an order trade on a bar whose open is at or after the order's
activation time, so with margin m an entry decided on the bar closing at t first trades on a bar opening at t + m or
later (m = 0: the next bar; m larger than one bar: skips bars). This holds for market orders too. Because the
submission time is t + m, the proposal's data timestamps age by m at risk-check time: a margin above the configured
data-age limit makes the risk engine reject for stale data, which is the intended conservative behaviour.

Result. `equity` is NET and fee-inclusive (fees and slippage are in it). `gross_realized_by_bar` is realized P&L
BEFORE fees, one entry per bar where it changed: it is not a per-round-trip figure and not strategy profit. A result
is `verified` only if reconcile() found nothing, the dataset had no gaps and no accounting-integrity block is on
record; otherwise `status` says why, and every finding stays in `reconcile_issues`. Findings are never repaired or
dropped. Any exception propagates and no result object exists.
"""
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from fractions import Fraction

from tradeplat.backtest.clock import HistoricalClock
from tradeplat.backtest.dataset import DatasetSnapshot
from tradeplat.backtest.events import EventLog
from tradeplat.backtest.feed import HistoricalFeed, View
from tradeplat.core.schemas import MarketSnapshot, TradeProposal
from tradeplat.paper.bars import identify
from tradeplat.paper.exchange import PaperExchange
from tradeplat.paper.fills import OrderType, exact_decimal
from tradeplat.paper.ledger import REALIZED

RUNNER_VERSION = 2  # bump when a timing, fill-order or result rule changes


@dataclass(frozen=True)
class Intent:
    proposal: TradeProposal
    market: MarketSnapshot
    kind: OrderType = OrderType.MARKET
    expires_at: datetime | None = None  # a resting order ends here (the adapter sets it from the signal's expiry)


@dataclass(frozen=True)
class RunResult:
    equity: tuple[Decimal, ...]  # NET: fee- and slippage-inclusive
    gross_realized_by_bar: tuple[Decimal, ...]  # GROSS of fees; only bars where realized P&L changed
    head_id: str  # hash-chain head of the bar events
    dataset_fingerprint: str
    approved: int
    rejected: int
    reconcile_issues: tuple[str, ...]
    complete: bool = True  # False: the dataset had gaps (research run)
    integrity_blocked: bool = False
    halted: bool = False  # information: a halt is a legitimate risk outcome, not by itself a failure
    settle_margin: timedelta = timedelta(0)

    @property
    def reconciled(self) -> bool:
        return not self.reconcile_issues

    @property
    def status(self) -> str:
        if self.reconcile_issues:
            return "failed_reconcile"
        if self.integrity_blocked:
            return "failed_integrity"
        return "verified" if self.complete else "incomplete"

    @property
    def verified(self) -> bool:
        return self.status == "verified"


Decide = Callable[[View], list[Intent]]


def run_backtest(dataset: DatasetSnapshot, exchange: PaperExchange, decide: Decide, *,
                 research_gaps: bool = False, settle_margin: timedelta = timedelta(0)) -> RunResult:
    if not isinstance(settle_margin, timedelta) or settle_margin < timedelta(0):
        raise ValueError("settle_margin must be a non-negative timedelta")
    clock = HistoricalClock(exchange.now)
    feed = HistoricalFeed(dataset, clock, research_gaps=research_gaps)
    log = EventLog()
    marks: dict[str, Decimal] = {}
    equity = [exchange.portfolio_snapshot(marks, exchange.now).equity]
    realized: list[Decimal] = []
    last_realized = -Fraction(exchange.ledger.balance(REALIZED))  # exact: never the ambient Decimal context
    approved = rejected = 0
    while (view := feed.advance()) is not None:
        for bar in view.last_batch:
            exchange.on_bar(bar)
            log.bar_accepted(view.now, bar.key, identify(bar).fingerprint)
            marks[bar.symbol] = bar.close
        equity.append(exchange.portfolio_snapshot(marks, view.now).equity)
        now_realized = -Fraction(exchange.ledger.balance(REALIZED))
        if now_realized != last_realized:
            realized.append(exact_decimal(now_realized - last_realized))
            last_realized = now_realized
        for it in decide(view):
            decision, _ = exchange.submit_entry(it.proposal, it.market, kind=it.kind, now=view.now + settle_margin,
                                                marks=dict(marks), expires_at=it.expires_at)
            approved, rejected = approved + decision.approved, rejected + (not decision.approved)
    issues = tuple(exchange.reconcile())
    return RunResult(tuple(equity), tuple(realized), log.head_id, dataset.fingerprint, approved, rejected, issues,
                     feed.complete, exchange.integrity_blocked, exchange.halted, settle_margin)
