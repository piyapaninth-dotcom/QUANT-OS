"""Pure OHLCV bar validation and identity (M5-G2-B). Nothing here touches the exchange.

validate -> normalise to UTC -> key and fingerprint. A bar that fails validation never gets an identity, so an invalid
bar can never pass as a replay of a valid one.

key         = symbol:timeframe:open_time (UTC ISO). For a UTC bar this is exactly the text Bar.key has always built, so
              existing fill ids and event ids do not change; the same instant written with another offset gives the
              same key.
fingerprint = SHA-256 of canonical JSON of every economically relevant field (canonical Decimal text, UTC ISO times,
              identity schema version), so 1.0 and 1.00 agree and any real difference does not.
Error messages are fixed text: they never echo a caller-supplied value.
"""
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from tradeplat.core.decimals import canonical_text, fits_exact_decimal
from tradeplat.core.timeframes import Timeframe
from tradeplat.paper.fills import Bar
from tradeplat.strategies.canonical import sha256_hex  # pure helper; extract to core if more modules need it

BAR_IDENTITY_VERSION = 1
_SYMBOL = re.compile(r"[A-Z0-9]{1,32}")  # no ':' (it separates the key parts); the form the exchange adapters emit


class BarError(ValueError):
    """The bar is not a valid closed OHLCV candle."""


class BarConflictError(ValueError):
    """Contract for the exchange (G2-C): a bar key was reused with different content."""


class BarOrderError(ValueError):
    """Contract for the exchange (G2-C): a bar older than the stream's committed chronology was offered."""


@dataclass(frozen=True)
class BarIdentity:
    key: str
    fingerprint: str


def _utc(t: object) -> datetime:
    if not isinstance(t, datetime) or t.utcoffset() is None:
        raise BarError("bar times must be timezone-aware datetimes")
    return t.astimezone(UTC)


def _number(x: object, positive: bool) -> Decimal:
    if not isinstance(x, Decimal) or not x.is_finite() or not fits_exact_decimal(x):
        raise BarError("bar prices and volume must be finite, representable Decimals")
    if x < 0 or (positive and x == 0):
        raise BarError("bar prices must be above zero and volume must not be negative")
    return x


def identify(bar: Bar) -> BarIdentity:
    """Validate `bar` completely, then return its key and fingerprint. Never mutates the bar."""
    if not isinstance(bar.symbol, str) or not _SYMBOL.fullmatch(bar.symbol):
        raise BarError("bar symbol is not valid")
    try:
        tf = Timeframe(bar.timeframe)
    except ValueError:
        raise BarError("bar timeframe is not supported") from None
    opened, closed_at = _utc(bar.open_time), _utc(bar.close_time)
    if not opened < closed_at:
        raise BarError("bar open time must be before its close time")
    if closed_at - opened != timedelta(milliseconds=tf.duration_ms):
        raise BarError("bar length does not match its timeframe")
    o, h, lo, c = (_number(x, True) for x in (bar.open, bar.high, bar.low, bar.close))
    volume = _number(bar.volume, False)
    if not (lo <= o <= h and lo <= c <= h):
        raise BarError("bar prices are inconsistent")
    if bar.closed is not True:
        raise BarError("only a closed bar is accepted")
    key = f"{bar.symbol}:{tf.value}:{opened.isoformat()}"
    fingerprint = sha256_hex({
        "v": BAR_IDENTITY_VERSION, "symbol": bar.symbol, "timeframe": tf.value, "open_time": opened.isoformat(),
        "close_time": closed_at.isoformat(), "open": canonical_text(o), "high": canonical_text(h),
        "low": canonical_text(lo), "close": canonical_text(c), "volume": canonical_text(volume), "closed": True})
    return BarIdentity(key, fingerprint)
