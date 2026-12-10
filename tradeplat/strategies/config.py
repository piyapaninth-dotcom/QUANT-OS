"""Frozen, versioned strategy configuration (M4.1).

Every strategy config carries its strategy id, strategy version and an explicit config version, validates its numbers
(no bool-as-number, no NaN or infinity), and has a stable `config_hash` that goes into every signal id. There are no
production trading defaults here: concrete strategies supply provisional research values, labelled as such.
"""
import math
from dataclasses import dataclass

from tradeplat.strategies.canonical import sha256_hex
from tradeplat.strategies.errors import InvalidConfig


def check_text(value: object, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise InvalidConfig(f"{name} must be a non-empty string")
    return value


def check_period(value: object, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise InvalidConfig(f"{name} must be a positive integer")
    return value


def check_finite(value: object, name: str, *, minimum: float | None = None, maximum: float | None = None,
                 positive: bool = False) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value):
        raise InvalidConfig(f"{name} must be a finite number")
    number = float(value)
    if positive and number <= 0:
        raise InvalidConfig(f"{name} must be positive")
    if minimum is not None and number < minimum:
        raise InvalidConfig(f"{name} must be at least {minimum}")
    if maximum is not None and number > maximum:
        raise InvalidConfig(f"{name} must be at most {maximum}")
    return number


def check_weight(value: object, name: str) -> float:
    return check_finite(value, name, minimum=0.0, maximum=1.0)


@dataclass(frozen=True)
class StrategyConfig:
    """Base for every strategy's configuration; subclasses add fields and extend `validate`."""
    strategy_id: str
    strategy_version: str
    config_version: int

    def __post_init__(self) -> None:
        self.validate()

    def validate(self) -> None:
        check_text(self.strategy_id, "strategy_id")
        check_text(self.strategy_version, "strategy_version")
        check_period(self.config_version, "config_version")

    @property
    def config_hash(self) -> str:
        return sha256_hex({"kind": "strategy-config-v1", "type": type(self).__name__, "config": self})
