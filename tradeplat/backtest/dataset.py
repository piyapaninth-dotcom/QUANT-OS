"""Immutable historical dataset snapshot (M6-S1). Offline: it holds bars it was given and reads nothing else.

build() validates every bar with bars.identify, normalises it to UTC and the canonical timeframe text, refuses
duplicates and conflicting copies of one bar, refuses a bar off the timeframe grid (so one symbol's bars cannot
overlap), detects missing bars per symbol, and orders everything by (close time, symbol). By default a dataset
with a gap is refused: nothing is interpolated. allow_gaps=True keeps the gaps in `.gaps` for the caller to report.

fingerprint = SHA-256 of (version, source, label, timeframe, symbols, every bar fingerprint in canonical order). Input
order does not change it. Bar prices are hashed through canonical decimal text, so no Decimal context is read.

Consumption: batches() yields one timestamp batch at a time (all bars closing at the same instant, ordered by symbol),
so a consumer holds only what it has already been given. The stored tuple is private by convention.
shortcut: one timeframe per dataset; mixed-timeframe datasets arrive with the multi-timeframe slice.
"""
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from itertools import groupby

from tradeplat.core.timeframes import Timeframe
from tradeplat.paper.bars import identify
from tradeplat.paper.fills import Bar
from tradeplat.paper.gaps import BarGap, detect_gap
from tradeplat.strategies.canonical import sha256_hex

DATASET_VERSION = 1
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_MS = timedelta(milliseconds=1)


class DatasetError(ValueError):
    """The bars cannot form a trustworthy dataset."""


@dataclass(frozen=True)
class Manifest:
    source: str  # where the bars came from
    label: str  # what they are, e.g. "hand-written test fixture"
    timeframe: str
    symbols: tuple[str, ...]
    first_open: datetime
    last_close: datetime
    bar_count: int


@dataclass(frozen=True)
class DatasetSnapshot:
    manifest: Manifest
    fingerprint: str
    gaps: tuple[BarGap, ...]
    _batches: tuple[tuple[Bar, ...], ...]

    def __len__(self) -> int:
        return self.manifest.bar_count

    def batches(self) -> Iterator[tuple[Bar, ...]]:
        yield from self._batches

    @classmethod
    def build(cls, bars: Iterable[Bar], *, source: str, label: str, allow_gaps: bool = False) -> DatasetSnapshot:
        if not source or not label:
            raise DatasetError("a dataset needs a source and a label")
        seen: dict[str, str] = {}
        clean: list[tuple[Bar, str]] = []
        for raw in bars:
            ident = identify(raw)  # BarError: invalid bar
            if ident.key in seen:
                raise DatasetError("conflicting bar" if seen[ident.key] != ident.fingerprint else "duplicate bar")
            seen[ident.key] = ident.fingerprint
            tf = Timeframe(raw.timeframe).value
            bar = replace(raw, timeframe=tf, open_time=raw.open_time.astimezone(UTC),
                          close_time=raw.close_time.astimezone(UTC))
            if not Timeframe(tf).is_aligned((bar.open_time - _EPOCH) // _MS):
                raise DatasetError("bar is not on its timeframe grid")
            clean.append((bar, ident.fingerprint))
        if not clean:
            raise DatasetError("a dataset needs at least one bar")
        if len({b.timeframe for b, _ in clean}) != 1:
            raise DatasetError("one timeframe per dataset")
        clean.sort(key=lambda p: (p[0].close_time, p[0].symbol))
        tf = clean[0][0].timeframe
        dur = Timeframe(tf).duration_ms
        last: dict[str, Bar] = {}
        gaps: list[BarGap] = []
        for bar, _ in clean:
            if (prev := last.get(bar.symbol)) is not None:
                if (gap := detect_gap(bar.symbol, tf, prev.open_time, bar.open_time, dur, bar.key)) is not None:
                    gaps.append(gap)
            last[bar.symbol] = bar
        if gaps and not allow_gaps:
            raise DatasetError(f"dataset has {len(gaps)} missing-bar gap(s); refusing an incomplete dataset")
        symbols = tuple(sorted(last))
        manifest = Manifest(source, label, tf, symbols, min(b.open_time for b, _ in clean),
                            clean[-1][0].close_time, len(clean))
        fp = sha256_hex({"v": DATASET_VERSION, "source": source, "label": label, "timeframe": tf,
                         "symbols": list(symbols), "bars": [f for _, f in clean]})
        batches = tuple(tuple(b for b, _ in grp) for _, grp in groupby(clean, key=lambda p: p[0].close_time))
        return cls(manifest, fp, tuple(gaps), batches)
