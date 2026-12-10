"""Explicit strategy registry (M4.1): keyed by (strategy id, strategy version).

An instance, not a global. No dynamic imports or discovery; registering never runs a strategy; duplicates and unknown
lookups are refused.
"""
from tradeplat.strategies.base import BaseStrategy
from tradeplat.strategies.errors import RegistryError


class StrategyRegistry:
    def __init__(self) -> None:
        self._items: dict[tuple[str, str], BaseStrategy] = {}

    def register(self, strategy: BaseStrategy) -> None:
        sid, ver = getattr(strategy, "strategy_id", None), getattr(strategy, "strategy_version", None)
        if not isinstance(sid, str) or not sid.strip() or not isinstance(ver, str) or not ver.strip():
            raise RegistryError("a strategy needs a non-empty strategy_id and strategy_version")
        if not isinstance(strategy, BaseStrategy):
            raise RegistryError("object does not implement the BaseStrategy interface")
        if (sid, ver) in self._items:
            raise RegistryError(f"strategy {sid} version {ver} is already registered")
        self._items[(sid, ver)] = strategy

    def get(self, strategy_id: str, strategy_version: str) -> BaseStrategy:
        try:
            return self._items[(strategy_id, strategy_version)]
        except KeyError:
            raise RegistryError(f"unknown strategy {strategy_id} version {strategy_version}") from None

    def keys(self) -> tuple[tuple[str, str], ...]:
        return tuple(sorted(self._items))

    def __len__(self) -> int:
        return len(self._items)
