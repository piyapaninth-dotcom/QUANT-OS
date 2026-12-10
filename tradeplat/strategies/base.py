"""The strategy interface (M4.1). A strategy is a pure function of (market context, config).

There is deliberately no order, portfolio, risk-approval or execution method here: a strategy only describes what it
sees. `MarketContext` (context.py) is the immutable, point-in-time input.
"""
from dataclasses import dataclass
from decimal import Decimal
from typing import Protocol, runtime_checkable

from tradeplat.strategies.config import StrategyConfig
from tradeplat.strategies.context import MarketContext
from tradeplat.strategies.contract import NoSignal, Signal


@dataclass(frozen=True)
class PositionParameters:
    """PROPOSED price levels only. Sizing, tick rounding and approval belong to the risk layer."""
    entry_zone_low: Decimal
    entry_zone_high: Decimal
    stop_loss: Decimal
    take_profit_levels: tuple[Decimal, ...]
    risk_reward: Decimal


@dataclass(frozen=True)
class StrategyMetadata:
    strategy_id: str
    strategy_version: str
    description: str
    long_only: bool = True
    research_baseline: bool = True  # a research baseline, not a proven edge
    confidence_is_probability: bool = False


@runtime_checkable
class BaseStrategy(Protocol):
    strategy_id: str
    strategy_version: str

    def validate_config(self, config: StrategyConfig) -> None: ...

    def evaluate(self, context: MarketContext, config: StrategyConfig) -> Signal | NoSignal: ...

    def calculate_position_parameters(self, context: MarketContext, config: StrategyConfig) -> PositionParameters: ...

    def get_metadata(self) -> StrategyMetadata: ...
