"""Walk-forward window generator (M6-S7-B). Pure and offline: it only cuts a dataset into windows; it runs nothing.

Units are timestamp batches, 0-based. Every segment is [start, stop) with the `warmup` batches before `start` available
to indicators only. Fold i moves everything forward by i * test batches, so test segments are contiguous and never
overlap. Rolling keeps the training length; expanding keeps the training start. `embargo` batches between validation
and test are scored by neither; they are past data by test time, so indicator warm-up may still read them.
A bar closing at or before a segment's `last_close` belongs to that segment or an earlier one.

`min_history` is the caller's declared number of bars the strategy needs at its first decision. That decision sees
`warmup + 1` bars, so a shorter warm-up is refused, never scored. A test window that does not fit completely is not
evaluated; the count of unused batches is reported.
"""
from dataclasses import asdict, dataclass
from datetime import datetime

from tradeplat.backtest.dataset import DatasetSnapshot
from tradeplat.strategies.canonical import sha256_hex

WALKFORWARD_VERSION = 1
ROLLING, EXPANDING = "rolling", "expanding"
_MIN_SCORED = 2  # same mechanical floor as the split: metrics need it; not a meaningful sample size


class WalkForwardError(ValueError):
    """`code` is one of: invalid_config, insufficient_warmup, incomplete_data, insufficient_data."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class WalkForwardConfig:
    mode: str
    train: int
    validation: int
    test: int
    min_history: int
    warmup: int = 0
    embargo: int = 0

    def __post_init__(self) -> None:
        floors = {"train": _MIN_SCORED, "validation": _MIN_SCORED, "test": _MIN_SCORED, "min_history": 1,
                  "warmup": 0, "embargo": 0}
        if self.mode not in (ROLLING, EXPANDING) or any(
                type(getattr(self, k)) is not int or getattr(self, k) < low for k, low in floors.items()):
            raise WalkForwardError("invalid_config")
        if self.warmup + 1 < self.min_history:
            raise WalkForwardError("insufficient_warmup")

    @property
    def fingerprint(self) -> str:
        return sha256_hex({"v": WALKFORWARD_VERSION, **asdict(self)})


@dataclass(frozen=True)
class Segment:
    warmup_start: int
    start: int
    stop: int  # exclusive
    warmup_first_close: datetime | None  # None without warm-up
    first_close: datetime  # of the scored bars
    last_close: datetime


@dataclass(frozen=True)
class FoldWindow:
    dataset_fingerprint: str
    config_fingerprint: str
    index: int
    train: Segment
    validation: Segment
    test: Segment

    @property
    def fingerprint(self) -> str:
        def seg(s: Segment) -> list[object]:
            return [s.warmup_start, s.start, s.stop, s.first_close.isoformat(), s.last_close.isoformat()]

        return sha256_hex({"v": WALKFORWARD_VERSION, "dataset": self.dataset_fingerprint,
                           "config": self.config_fingerprint, "index": self.index, "train": seg(self.train),
                           "validation": seg(self.validation), "test": seg(self.test)})


@dataclass(frozen=True)
class WalkForwardWindows:
    folds: tuple[FoldWindow, ...]
    unused_trailing: int  # batches after the last test window


def make_windows(dataset: DatasetSnapshot, config: WalkForwardConfig) -> WalkForwardWindows:
    if dataset.gaps:
        raise WalkForwardError("incomplete_data")
    closes = [batch[0].close_time for batch in dataset.batches()]
    w = config.warmup

    def segment(start: int, stop: int) -> Segment:
        return Segment(start - w, start, stop, closes[start - w] if w else None, closes[start], closes[stop - 1])

    folds: list[FoldWindow] = []
    last_stop = 0
    while True:
        shift = len(folds) * config.test
        train_start = w if config.mode == EXPANDING else w + shift
        train_stop = w + shift + config.train
        val_stop = train_stop + config.validation
        test_start = val_stop + config.embargo
        test_stop = test_start + config.test
        if test_stop > len(closes):
            break
        folds.append(FoldWindow(dataset.fingerprint, config.fingerprint, len(folds),
                                segment(train_start, train_stop), segment(train_stop, val_stop),
                                segment(test_start, test_stop)))
        last_stop = test_stop
    if not folds:
        raise WalkForwardError("insufficient_data")
    return WalkForwardWindows(tuple(folds), len(closes) - last_stop)
