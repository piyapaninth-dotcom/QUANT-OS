"""Canonical market data shapes. Every provider adapter converts its exchange's format into these.

Strict on purpose: floats are refused (prices must be built from strings or Decimals), unknown fields are refused,
NaN/Infinity cannot be constructed. A candle that is merely *wrong* (high below low, negative volume) CAN be built,
so that validation can report it as a recorded issue instead of crashing the adapter (see validation.py).

Normalised on the way in: every timestamp becomes UTC, and a negative zero becomes a plain zero.
"""
from datetime import UTC, datetime
from decimal import Decimal
from enum import StrEnum
from typing import Annotated

from pydantic import AfterValidator, AwareDatetime, Field, PlainSerializer

from tradeplat.core.schemas import Strict, SymbolRules
from tradeplat.core.timeframes import Timeframe


class Exchange(StrEnum):
    BINANCE = "binance"
    BYBIT = "bybit"


def _plain(value: Decimal) -> str:
    # str(Decimal("0.00000001")) is "1E-8": scientific notation must never reach an API client.
    return format(value, "f")


def _no_negative_zero(value: Decimal) -> Decimal:
    # copy_abs() is exact. (`value + 0` would round to the 28-digit default context.)
    return value.copy_abs() if value.is_zero() else value


def _to_utc(value: datetime) -> datetime:
    return value.astimezone(UTC)


# A finite Decimal that always serializes to JSON as a plain string, e.g. "0.00000001", and never as "-0".
PlainDecimal = Annotated[
    Decimal,
    Field(allow_inf_nan=False),
    AfterValidator(_no_negative_zero),
    PlainSerializer(_plain, return_type=str, when_used="json"),
]
# Timezone-aware input only (naive is refused); stored and serialized in UTC, e.g. "2026-12-07T13:00:05Z".
UtcDatetime = Annotated[AwareDatetime, AfterValidator(_to_utc)]

SYMBOL_PATTERN = r"^[A-Z0-9]{2,20}$"


class Frozen(Strict):
    model_config = {"frozen": True, "strict": True}


class Candle(Frozen):
    """One OHLCV bar. Whether it is *closed* is decided by closure.py, never assumed."""
    exchange: Exchange
    symbol: str = Field(pattern=SYMBOL_PATTERN)
    timeframe: Timeframe
    open_time_ms: int = Field(ge=0)  # UTC milliseconds
    open: PlainDecimal
    high: PlainDecimal
    low: PlainDecimal
    close: PlainDecimal
    volume: PlainDecimal  # base asset
    quote_volume: PlainDecimal | None = None
    trade_count: int | None = Field(default=None, ge=0)
    provider_close_time_ms: int | None = None  # as reported by the exchange, if it reports one
    source: str = Field(min_length=1, max_length=64)  # provenance, e.g. "binance:spot:rest"
    fetched_at: UtcDatetime

    @property
    def values(self) -> tuple[Decimal | int | None, ...]:
        """Everything that makes two copies 'the same candle'. Only provenance (source, fetch time) is excluded."""
        return (self.open, self.high, self.low, self.close, self.volume, self.quote_volume, self.trade_count,
                self.provider_close_time_ms)


class Ticker(Frozen):
    """Latest price snapshot of one trading pair."""
    exchange: Exchange
    symbol: str = Field(pattern=SYMBOL_PATTERN)
    last_price: PlainDecimal
    bid: PlainDecimal | None = None
    ask: PlainDecimal | None = None
    volume_24h: PlainDecimal  # base asset
    quote_volume_24h: PlainDecimal
    price_change_pct_24h: PlainDecimal | None = None
    exchange_time_ms: int | None = None
    source: str = Field(min_length=1, max_length=64)
    fetched_at: UtcDatetime


class SymbolInfo(Frozen):
    """One spot trading pair and its exchange trading filters."""
    exchange: Exchange
    symbol: str = Field(pattern=SYMBOL_PATTERN)
    base_asset: str = Field(min_length=1, max_length=20)
    quote_asset: str = Field(min_length=1, max_length=20)
    is_trading: bool
    tick_size: PlainDecimal
    step_size: PlainDecimal
    min_qty: PlainDecimal
    max_qty: PlainDecimal
    min_notional: PlainDecimal
    source: str = Field(min_length=1, max_length=64)
    fetched_at: UtcDatetime

    def to_rules(self) -> SymbolRules:
        """The shape the risk engine already uses. Raises if the exchange sent unusable filters."""
        return SymbolRules(tick_size=self.tick_size, step_size=self.step_size, min_qty=self.min_qty,
                           max_qty=self.max_qty, min_notional=self.min_notional)
