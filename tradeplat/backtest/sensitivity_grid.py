"""Parameter-sensitivity grid expansion (M6-S8-B). Pure: it builds configurations and runs, ranks or picks nothing.

The base configuration is always the first entry. `one_at_a_time` adds each single declared change; `full_grid` adds the
Cartesian product of the declared values (parameters not listed stay at the base). Parameter names are sorted, values
keep their declared order. `max_configs` bounds the number of expansions, base included, and is checked from the list
lengths BEFORE anything is built. A combination the strategy refuses is kept as `invalid_config` with the exception type
only; identical configurations collapse into one entry that keeps every way it was requested.
"""
from dataclasses import dataclass, fields, replace
from itertools import product
from math import prod
from typing import Any

from tradeplat.strategies.base import BaseStrategy
from tradeplat.strategies.canonical import canonical_json, sha256_hex
from tradeplat.strategies.config import StrategyConfig
from tradeplat.strategies.errors import StrategyError

GRID_VERSION = 1
ONE_AT_A_TIME, FULL_GRID = "one_at_a_time", "full_grid"
VALID, INVALID = "valid", "invalid_config"
_IDENTITY = frozenset({"strategy_id", "strategy_version", "config_version"})

Changes = tuple[tuple[str, Any], ...]  # (parameter, value), sorted by parameter; () is the base itself


class GridError(ValueError):
    """`code` is one of: invalid_grid, too_many_configs, invalid_base."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def _frozen(value: Any) -> Any:
    return tuple(_frozen(v) for v in value) if isinstance(value, list | tuple) else value


@dataclass(frozen=True)
class SensitivityGridConfig:
    base: StrategyConfig
    parameters: tuple[tuple[str, tuple[Any, ...]], ...]  # build with `of`
    mode: str
    max_configs: int

    @classmethod
    def of(cls, base: StrategyConfig, parameters: dict[str, list[Any]], mode: str,
           max_configs: int) -> SensitivityGridConfig:
        if not isinstance(parameters, dict) or not all(isinstance(v, list | tuple) for v in parameters.values()) \
                or not all(isinstance(k, str) for k in parameters):
            raise GridError("invalid_grid")
        return cls(base, tuple((k, _frozen(parameters[k])) for k in sorted(parameters)), mode, max_configs)

    def __post_init__(self) -> None:
        names = [n for n, _ in self.parameters]
        allowed = {f.name for f in fields(self.base)} - _IDENTITY
        if (self.mode not in (ONE_AT_A_TIME, FULL_GRID) or type(self.max_configs) is not int or self.max_configs < 1
                or not names or names != sorted(set(names)) or not set(names) <= allowed
                or not all(values for _, values in self.parameters)):
            raise GridError("invalid_grid")
        try:
            canonical_json(self.parameters)  # NaN, infinity or an unserializable value
        except (TypeError, ValueError):
            raise GridError("invalid_grid") from None


@dataclass(frozen=True)
class GridEntry:
    fingerprint: str  # the config hash; for a refused combination, a hash of the requested values
    code: str
    config: StrategyConfig | None
    requested_as: tuple[Changes, ...]  # every expansion that produced it
    error: str | None = None


@dataclass(frozen=True)
class SensitivityGrid:
    mode: str
    base_fingerprint: str
    parameters: tuple[tuple[str, tuple[Any, ...]], ...]
    max_configs: int
    entries: tuple[GridEntry, ...]  # base first, then in expansion order

    @property
    def requested(self) -> int:  # the multiple-testing count before collapsing duplicates
        return sum(len(e.requested_as) for e in self.entries)

    @property
    def fingerprint(self) -> str:
        return sha256_hex({"v": GRID_VERSION, "mode": self.mode, "base": self.base_fingerprint,
                           "parameters": self.parameters, "max_configs": self.max_configs,
                           "entries": [[e.fingerprint, e.code, e.requested_as, e.error] for e in self.entries]})


def expand(grid: SensitivityGridConfig, strategy: BaseStrategy) -> SensitivityGrid:
    base = grid.base
    try:
        strategy.validate_config(base)
    except (StrategyError, TypeError, ValueError):
        raise GridError("invalid_base") from None
    sizes = [len(values) for _, values in grid.parameters]
    if 1 + (sum(sizes) if grid.mode == ONE_AT_A_TIME else prod(sizes)) > grid.max_configs:
        raise GridError("too_many_configs")

    requests: list[Changes] = [()]
    if grid.mode == ONE_AT_A_TIME:
        requests += [((name, v),) for name, values in grid.parameters for v in values]
    else:
        names = [name for name, _ in grid.parameters]
        requests += [tuple(zip(names, combo, strict=True)) for combo in product(*(v for _, v in grid.parameters))]

    found: dict[str, tuple[str, StrategyConfig | None, list[Changes], str | None]] = {}
    for changes in requests:
        config: StrategyConfig | None = None
        error = None
        try:
            config = replace(base, **dict(changes))
            strategy.validate_config(config)
            key, code = config.config_hash, VALID
        except (StrategyError, TypeError, ValueError) as exc:
            values = {f.name: getattr(base, f.name) for f in fields(base)} | dict(changes)
            key, code, config, error = sha256_hex({"refused": values}), INVALID, None, type(exc).__name__
        found.setdefault(key, (code, config, [], error))[2].append(changes)
    entries = tuple(GridEntry(key, code, config, tuple(asked), error)
                    for key, (code, config, asked, error) in found.items())
    return SensitivityGrid(grid.mode, base.config_hash, grid.parameters, grid.max_configs, entries)
