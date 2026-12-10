"""Strict, pure parser for a recorded Binance REST order-book snapshot (`/api/v3/depth`). M2-C5d.

Nothing here fetches, stores or streams anything: the depth path is NOT on the transport allowlist and no caller exists.
A snapshot is a picture of the book at one instant, NOT proof that an order could fill at those prices, and NOT a
synchronised WebSocket book (that needs update ids and replay: M2-C7). `lastUpdateId` is an exchange sequence number,
never a timestamp; the observation time, if any, is whatever the caller says it is.

Rules (nothing is sorted, deduplicated, truncated or repaired; the first problem rejects the whole payload):
  * payload is exactly {lastUpdateId, bids, asks}; lastUpdateId a positive int (not a bool);
  * each side a non-empty list of at most `max_depth` levels; each level exactly [price, quantity] as plain decimal
    strings (no exponent, sign, NaN, Infinity), both strictly positive;
  * bids strictly descending, asks strictly ascending (so no duplicate price), best bid strictly below best ask.
"""
import re
from collections.abc import Mapping
from datetime import datetime
from decimal import Decimal
from typing import Any, Literal

from tradeplat.market_data.models import SYMBOL_PATTERN, Exchange, Frozen, PlainDecimal, UtcDatetime

DEFAULT_MAX_DEPTH = 100  # levels per side; deliberately below Binance's own 5000 maximum
_DECIMAL = re.compile(r"[0-9]{1,40}(\.[0-9]{1,40})?")  # not \d: that also accepts Arabic-Indic digits
_SYMBOL = re.compile(SYMBOL_PATTERN)
_KEYS = frozenset({"lastUpdateId", "bids", "asks"})


class OrderBookError(ValueError):
    """The snapshot (or an argument) was refused. The message never echoes payload content."""


class OrderBookLevel(Frozen):
    price: PlainDecimal
    quantity: PlainDecimal


class OrderBookSnapshot(Frozen):
    exchange: Exchange
    symbol: str
    last_update_id: int
    bids: tuple[OrderBookLevel, ...]  # best (highest) first
    asks: tuple[OrderBookLevel, ...]  # best (lowest) first
    observed_at: UtcDatetime | None = None  # supplied by the caller, never inferred
    status: Literal["REST_SNAPSHOT_ONLY"] = "REST_SNAPSHOT_ONLY"  # not executable, not a synchronised book


def _plain(value: object, what: str) -> Decimal:
    if not isinstance(value, str) or not _DECIMAL.fullmatch(value):
        raise OrderBookError(f"{what} is not a plain decimal string")
    d = Decimal(value)
    if d <= 0:
        raise OrderBookError(f"{what} must be positive")
    return d


def _side(raw: object, name: str, max_depth: int, *, descending: bool) -> tuple[OrderBookLevel, ...]:
    if not isinstance(raw, list):
        raise OrderBookError(f"{name} is not a list")
    if not raw:
        raise OrderBookError(f"{name} is empty")
    if len(raw) > max_depth:
        raise OrderBookError(f"{name} has more than {max_depth} levels")
    levels: list[OrderBookLevel] = []
    for row in raw:
        if not isinstance(row, list) or len(row) != 2:
            raise OrderBookError(f"a {name} level is not [price, quantity]")
        price, quantity = _plain(row[0], f"{name} price"), _plain(row[1], f"{name} quantity")
        levels.append(OrderBookLevel(price=price, quantity=quantity))
    for before, after in zip(levels, levels[1:], strict=False):
        if before.price == after.price:
            raise OrderBookError(f"{name} repeats a price")
        if (before.price < after.price) if descending else (before.price > after.price):
            raise OrderBookError(f"{name} is not sorted best first")
    return tuple(levels)


def parse_order_book(
    payload: object, *, exchange: str | Exchange, symbol: str, observed_at: datetime | None = None,
    max_depth: int = DEFAULT_MAX_DEPTH,
) -> OrderBookSnapshot:
    """Raises OrderBookError. Pure: no clock, network or database."""
    if isinstance(max_depth, bool) or not isinstance(max_depth, int) or max_depth < 1:
        raise OrderBookError("max_depth must be a positive integer")
    try:
        ex = Exchange(exchange)
    except ValueError:
        raise OrderBookError("unknown exchange") from None
    if not isinstance(symbol, str) or not _SYMBOL.fullmatch(symbol):
        raise OrderBookError("invalid symbol")
    if observed_at is not None and (not isinstance(observed_at, datetime) or observed_at.tzinfo is None):
        raise OrderBookError("observed_at must be a timezone-aware datetime")
    if not isinstance(payload, Mapping) or set(payload) != _KEYS:
        raise OrderBookError("payload must have exactly lastUpdateId, bids and asks")
    update_id: Any = payload["lastUpdateId"]
    if isinstance(update_id, bool) or not isinstance(update_id, int) or update_id <= 0:
        raise OrderBookError("lastUpdateId must be a positive integer")
    bids = _side(payload["bids"], "bids", max_depth, descending=True)
    asks = _side(payload["asks"], "asks", max_depth, descending=False)
    if bids[0].price >= asks[0].price:
        raise OrderBookError("the book is crossed or locked")
    return OrderBookSnapshot(exchange=ex, symbol=symbol, last_update_id=update_id, bids=bids, asks=asks,
                             observed_at=observed_at)
