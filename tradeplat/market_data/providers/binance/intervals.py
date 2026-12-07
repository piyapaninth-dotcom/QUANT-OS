"""Our eight timeframes <-> Binance interval strings. Anything else (3m, 1M, 1s ...) is unsupported by design."""
from tradeplat.core.timeframes import Timeframe
from tradeplat.market_data.providers.base import UnsupportedInterval

_TO_BINANCE: dict[Timeframe, str] = {
    Timeframe.M1: "1m",
    Timeframe.M5: "5m",
    Timeframe.M15: "15m",
    Timeframe.M30: "30m",
    Timeframe.H1: "1h",
    Timeframe.H4: "4h",
    Timeframe.D1: "1d",
    Timeframe.W1: "1w",
}
_FROM_BINANCE = {v: k for k, v in _TO_BINANCE.items()}


def to_binance(timeframe: Timeframe) -> str:
    try:
        return _TO_BINANCE[timeframe]
    except KeyError:  # a timeframe added to the enum but not wired here: refuse, never guess
        raise UnsupportedInterval(f"{timeframe!r} has no Binance interval") from None


def from_binance(interval: str) -> Timeframe:
    try:
        return _FROM_BINANCE[interval]
    except KeyError:
        raise UnsupportedInterval(f"Binance interval {interval!r} is not one of the supported timeframes") from None
