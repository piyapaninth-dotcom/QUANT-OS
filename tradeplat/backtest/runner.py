"""Backtest runner (M6-S3). Offline: drives the guarded feed through a PaperExchange; no network, no real money.

Per published batch, in this fixed order:
1. every bar of the batch goes to exchange.on_bar (orders placed earlier may fill; orders placed on THIS view cannot,
   because they do not exist yet): a decision made at view N can first trade on bar N+1;
2. the account is valued at the batch's closes and one equity point is recorded (fees and slippage are inside it);
3. the caller's `decide(view)` returns entry Intents, each submitted through exchange.submit_entry, so the risk engine
   runs before every order and a rejection is stored by the exchange. The runner has no other way to create orders.

`decide` receives only a View. It cannot reach the feed, dataset or exchange.

Result: equity curve (one point before the first bar, then one per batch), per-bar gross realized P&L on bars that
closed something (a documented simplification: it is NOT a per-round-trip P&L; fees are inside the equity curve but
not in this list), the event-chain head, and a final exchange.reconcile() result. A run whose reconcile() reports
anything is flagged `reconciled=False` and must not be trusted.
"""
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal

from tradeplat.backtest.clock import HistoricalClock
from tradeplat.backtest.dataset import DatasetSnapshot
from tradeplat.backtest.events import EventLog
from tradeplat.backtest.feed import HistoricalFeed, View
from tradeplat.core.schemas import MarketSnapshot, TradeProposal
from tradeplat.paper.exchange import PaperExchange
from tradeplat.paper.fills import OrderType
from tradeplat.paper.ledger import REALIZED


@dataclass(frozen=True)
class Intent:
    proposal: TradeProposal
    market: MarketSnapshot
    kind: OrderType = OrderType.MARKET


@dataclass(frozen=True)
class RunResult:
    equity: tuple[Decimal, ...]
    realized_by_bar: tuple[Decimal, ...]  # gross of fees; only bars where realized P&L changed
    head_id: str  # hash-chain head of the bar events
    dataset_fingerprint: str
    approved: int
    rejected: int
    reconcile_issues: tuple[str, ...]

    @property
    def reconciled(self) -> bool:
        return not self.reconcile_issues


Decide = Callable[[View], list[Intent]]


def run_backtest(dataset: DatasetSnapshot, exchange: PaperExchange, decide: Decide, *,
                 research_gaps: bool = False) -> RunResult:
    clock = HistoricalClock(exchange.now)
    feed = HistoricalFeed(dataset, clock, research_gaps=research_gaps)
    log = EventLog()
    marks: dict[str, Decimal] = {}
    equity = [exchange.portfolio_snapshot(marks, exchange.now).equity]
    realized: list[Decimal] = []
    last_realized = -exchange.ledger.balance(REALIZED)
    approved = rejected = 0
    while (view := feed.advance()) is not None:
        for bar in view.last_batch:
            exchange.on_bar(bar)
            log.bar_accepted(view.now, bar.key, f"{bar.symbol}:{bar.close}")
            marks[bar.symbol] = bar.close
        equity.append(exchange.portfolio_snapshot(marks, view.now).equity)
        now_realized = -exchange.ledger.balance(REALIZED)
        if now_realized != last_realized:
            realized.append(now_realized - last_realized)
            last_realized = now_realized
        for it in decide(view):
            decision, _ = exchange.submit_entry(it.proposal, it.market, kind=it.kind, now=view.now, marks=dict(marks))
            approved, rejected = approved + decision.approved, rejected + (not decision.approved)
    return RunResult(tuple(equity), tuple(realized), log.head_id, dataset.fingerprint, approved, rejected,
                     tuple(exchange.reconcile()))
