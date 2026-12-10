"""Two tiny pure helpers shared by the strategies. Moved out of trend.py so the other strategies no longer import
another strategy's private names; behaviour is unchanged (same Decimal conversion, same exception)."""
from decimal import Decimal

from tradeplat.strategies.errors import InvalidContext


def need[T](value: T | None) -> T:
    """An observation that the decision already checked must have a value; anything else is a context defect."""
    if value is None:
        raise InvalidContext("an observation that should have a value has none")
    return value


def dec(x: float) -> Decimal:
    """The Decimal with the shortest repr of a float (so 0.1 becomes Decimal('0.1'), not its binary expansion)."""
    return Decimal(repr(x))
