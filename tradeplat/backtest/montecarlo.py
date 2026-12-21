"""Deterministic resampling of past trade P&L (M6-S9-B). Pure and offline; it reads no strategy and feeds no choice.

The input is the NET P&L of completed out-of-sample round trips, grouped by fold. This is resampling of what already
happened, not a forecast, and more paths add no new observations.

Methods: `iid` draws each trade independently from all folds together. `block` is a circular moving-block bootstrap
inside each fold: every fold gets as many trades as it had, so no block crosses a fold boundary. Every path has as many
trades as the source. A block at least as long as its fold can only rotate or repeat it (`degenerate_blocks`).

Accounting is additive fixed money on the initial capital: no resizing, compounding or capital limits. Drawdown is at
trade closes only (not intratrade), from the starting capital. A path that ever reaches zero or below stays `ruined`
and stays in every statistic. Arithmetic is exact; results are rounded once, half-even, to 28 digits.
"""
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from decimal import Decimal
from fractions import Fraction
from itertools import count

from tradeplat.backtest.metrics import _dec, _exact
from tradeplat.strategies.canonical import sha256_hex

MONTECARLO_VERSION = 1
IID, BLOCK = "iid", "block"
OK, INSUFFICIENT = "ok", "insufficient_sample"
PERCENTILES = (5, 25, 50, 75, 95)
_SPACE = 2**256


class MonteCarloError(ValueError):
    """`code` is one of: invalid_config, too_many_paths, invalid_input."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class MonteCarloConfig:
    method: str
    seed: int
    paths: int
    max_paths: int
    block_length: int | None = None
    min_trades: int = 2

    def __post_init__(self) -> None:
        ints = (self.seed, self.paths, self.max_paths, self.min_trades)
        block_ok = (self.block_length is None if self.method == IID
                    else type(self.block_length) is int and self.block_length >= 1)
        if (self.method not in (IID, BLOCK) or any(type(x) is not int for x in ints) or self.paths < 1
                or self.min_trades < 2 or not block_ok):
            raise MonteCarloError("invalid_config")
        if self.paths > self.max_paths:
            raise MonteCarloError("too_many_paths")


@dataclass(frozen=True)
class Path:
    net_return: Decimal
    trade_close_drawdown: Decimal
    ruined: bool


@dataclass(frozen=True)
class Distribution:
    minimum: Decimal
    percentiles: tuple[tuple[int, Decimal], ...]  # nearest rank
    maximum: Decimal


@dataclass(frozen=True)
class MonteCarloResult:
    config: MonteCarloConfig
    status: str
    source_fingerprint: str
    source_trades: int
    fold_trades: tuple[int, ...]
    initial_capital: Decimal
    degenerate_blocks: bool
    paths: tuple[Path, ...] = ()
    net_return: Distribution | None = None
    trade_close_drawdown: Distribution | None = None
    loss_paths: int | None = None  # ended below the starting capital
    ruin_paths: int | None = None


def _words(config: MonteCarloConfig, source_fingerprint: str, path: int) -> Callable[[], int]:
    """The random stream of one path: a different method, block length, seed or source is a different stream."""
    counter = count()

    def word() -> int:
        return int(sha256_hex([MONTECARLO_VERSION, config.method, config.block_length, config.seed, source_fingerprint,
                               path, next(counter)]), 16)

    return word


def _below(n: int, word: Callable[[], int]) -> int:
    """Uniform in range(n): words in the incomplete last block of n are rejected, so there is no modulo bias."""
    limit = _SPACE - _SPACE % n
    while (w := word()) >= limit:
        pass
    return w % n


def _resample(folds: Sequence[Sequence[Fraction]], config: MonteCarloConfig,
              word: Callable[[], int]) -> list[Fraction]:
    out: list[Fraction] = []
    if config.block_length is None:
        pool = [p for fold in folds for p in fold]
        return [pool[_below(len(pool), word)] for _ in pool]
    for fold in folds:
        n, drawn = len(fold), 0
        while drawn < n:
            start = _below(n, word)
            take = min(config.block_length, n - drawn)
            out += [fold[(start + k) % n] for k in range(take)]
            drawn += take
    return out


def _path(pnl: list[Fraction], capital: Fraction) -> tuple[Fraction, Fraction, bool]:
    equity, peak, drawdown, ruined = capital, capital, Fraction(0), False
    for p in pnl:
        equity += p
        peak = max(peak, equity)
        drawdown = max(drawdown, (peak - equity) / peak)
        ruined = ruined or equity <= 0
    return equity / capital - 1, drawdown, ruined


def _distribution(values: list[Fraction]) -> Distribution:
    v = sorted(values)
    return Distribution(_dec(v[0]), tuple((p, _dec(v[(p * len(v) + 99) // 100 - 1])) for p in PERCENTILES),
                        _dec(v[-1]))


def simulate(fold_pnl: Sequence[Sequence[Decimal]], initial_capital: Decimal, source_fingerprint: str,
             config: MonteCarloConfig) -> MonteCarloResult:
    try:
        folds = [[_exact(p) for p in fold] for fold in fold_pnl]
        capital = _exact(initial_capital)
    except (ValueError, TypeError, AttributeError):
        raise MonteCarloError("invalid_input") from None
    if capital <= 0 or not source_fingerprint:
        raise MonteCarloError("invalid_input")
    sizes = tuple(len(f) for f in folds)
    degenerate = config.block_length is not None and any(0 < n <= config.block_length for n in sizes)
    result = (config, INSUFFICIENT, source_fingerprint, sum(sizes), sizes, initial_capital, degenerate)
    if sum(sizes) < config.min_trades:
        return MonteCarloResult(*result)
    raw = [_path(_resample(folds, config, _words(config, source_fingerprint, i)), capital)
           for i in range(config.paths)]
    return MonteCarloResult(
        config, OK, source_fingerprint, sum(sizes), sizes, initial_capital, degenerate,
        tuple(Path(_dec(r), _dec(d), ruined) for r, d, ruined in raw),
        _distribution([r for r, _, _ in raw]), _distribution([d for _, d, _ in raw]),
        sum(r < 0 for r, _, _ in raw), sum(ruined for _, _, ruined in raw))
