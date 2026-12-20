"""Guarded historical feed (M6-S2). Offline; it submits no orders and fills nothing.

The runner owns a HistoricalFeed. Each advance() takes the next timestamp batch from the dataset, moves the injected
clock to that batch's close time, publishes the WHOLE batch at once and returns a View. Strategy code receives only
Views, never the feed or the dataset, so:
* a View holds only bars that closed at or before View.now (its history tuples are immutable copies, so an old View
  can never show a later bar);
* there is no way to ask for a future index, a later batch, a rewind or a replay: advance() only moves forward, a
  consumed batch is gone, and a failure (clock rollback, malformed batch) kills the feed rather than skipping data;
* all symbols closing at the same instant appear together, in symbol order, or not at all.

Gaps: a dataset with missing bars is refused. research_gaps=True lets a research run proceed, but feed.complete is
False, View.complete is False, and a View lists only the gaps revealed by bars it already contains.

Execution boundary: a signal made from a View may only execute on a bar that opens at or after View.now
(View.can_execute_on). The runner must enforce it too; the feed only states it.
shortcut: history tuples are re-copied per batch (O(n^2) in bars per symbol; ~1 s for 40k bars), upgrade to a chunked
persistent sequence beyond ~1e6 bars per symbol.
"""
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from types import MappingProxyType

from tradeplat.backtest.clock import HistoricalClock, to_utc
from tradeplat.backtest.dataset import DatasetSnapshot
from tradeplat.paper.fills import Bar
from tradeplat.paper.gaps import BarGap


class FeedError(ValueError):
    """The feed refused to start or failed closed."""


class LookAheadError(FeedError):
    """Something not yet published was asked for."""


@dataclass(frozen=True, slots=True)
class View:
    now: datetime  # UTC; the close time of the newest published batch
    batches_seen: int
    complete: bool  # False only for a research run over a dataset with gaps
    last_batch: tuple[Bar, ...]  # the newest batch, in symbol order
    gaps: tuple[BarGap, ...]  # gaps revealed by bars already published
    _hist: Mapping[str, tuple[Bar, ...]] = field(repr=False)

    def history(self, symbol: str) -> tuple[Bar, ...]:
        """Every published bar of `symbol`, oldest first. A symbol not yet published gives ()."""
        return self._hist.get(symbol, ())

    def latest(self, symbol: str) -> Bar | None:
        h = self.history(symbol)
        return h[-1] if h else None

    def at(self, symbol: str, index: int) -> Bar:
        h = self.history(symbol)
        if not 0 <= index < len(h):
            raise LookAheadError("that bar has not been published")
        return h[index]

    def can_execute_on(self, bar_open: datetime) -> bool:
        """A signal from this View may only trade on a bar that opens at or after now."""
        return to_utc(bar_open) >= self.now


class HistoricalFeed:
    def __init__(self, dataset: DatasetSnapshot, clock: HistoricalClock, *, research_gaps: bool = False) -> None:
        if dataset.gaps and not research_gaps:
            raise FeedError(f"dataset has {len(dataset.gaps)} missing-bar gap(s); run refused")
        self._it = dataset.batches()
        self._clock = clock
        self._gaps = {g.revealed_by_bar_key: g for g in dataset.gaps}
        self._revealed: tuple[BarGap, ...] = ()
        self._hist: dict[str, tuple[Bar, ...]] = {}
        self._seen = 0
        self._dead = False
        self.complete = not dataset.gaps

    def advance(self) -> View | None:
        """Publish the next whole timestamp batch, or return None when the data is finished."""
        if self._dead:
            raise FeedError("the feed failed closed")
        batch = next(self._it, None)
        if batch is None:
            return None
        try:
            t = batch[0].close_time
            symbols = [b.symbol for b in batch]
            if any(b.close_time != t for b in batch) or symbols != sorted(set(symbols)):
                raise FeedError("malformed batch")
            self._clock.advance_to(t)  # ClockError if the clock is already past this batch
            hist = dict(self._hist)
            for b in batch:
                hist[b.symbol] = hist.get(b.symbol, ()) + (b,)
            revealed = self._revealed + tuple(g for b in batch if (g := self._gaps.get(b.key)) is not None)
            own = tuple(b for b in batch)  # a new tuple: never the dataset's own batch object
            view = View(t, self._seen + 1, self.complete, own, revealed, MappingProxyType(hist))
        except BaseException:
            self._dead = True
            raise
        self._hist, self._revealed, self._seen = hist, revealed, self._seen + 1  # the one publication point
        return view
