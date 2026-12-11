"""Strict, pure parsing of a Binance-style kline stream message into a `KlineNotice` (M2-C7).

A notice is a doorbell, never a candle: it carries no prices and nothing is stored from it. `closed` is what the sender
claims; it does not say that the candle has passed the settle margin at a trusted time (closure.py), and `event_time_ms`
is not a clock. Candles are written only by the REST backfill.

The field names (`e`, `E`, `s`, `k.t`, `k.T`, `k.s`, `k.i`, `k.x`) are PROVISIONAL: they have not been verified against
official provider documentation. There is no connection code here.
"""
import json
from dataclasses import dataclass
from typing import Any

from tradeplat.core.timeframes import Timeframe
from tradeplat.market_data.models import Exchange

MAX_MESSAGE_BYTES = 4_096
_MAX_TIME_MS = 10**14  # about the year 5138: anything larger is not a time


class NoticeError(ValueError):
    """The message cannot be trusted as a notice for the expected series. Nothing is repaired."""


@dataclass(frozen=True)
class KlineNotice:
    exchange: Exchange
    symbol: str
    timeframe: Timeframe
    open_time_ms: int
    close_time_ms: int
    event_time_ms: int
    closed: bool

    @property
    def identity(self) -> str:
        return (f"{self.exchange.value}:{self.symbol}:{self.timeframe.value}:{self.open_time_ms}:"
                f"{self.event_time_ms}:{int(self.closed)}")


def _no_number(text: str) -> Any:
    raise NoticeError("decimal, exponent and non-finite JSON numbers are not allowed")


def _no_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out = dict(pairs)
    if len(out) != len(pairs):
        raise NoticeError("duplicate JSON key")
    return out


def _flat(value: dict[str, Any], skip: str = "") -> None:
    if any(isinstance(v, dict | list) for key, v in value.items() if key != skip):
        raise NoticeError("unexpected nested structure")


def _time(value: Any, name: str) -> int:
    if type(value) is not int or not 0 <= value < _MAX_TIME_MS:
        raise NoticeError(f"{name} must be a whole number of milliseconds")
    return value


def parse_kline_notice(payload: str | bytes, *, exchange: Exchange, symbol: str, timeframe: Timeframe) -> KlineNotice:
    """Parse one message for exactly the expected series, or raise NoticeError."""
    if exchange is not Exchange.BINANCE or not isinstance(timeframe, Timeframe):
        raise NoticeError("only the Binance message format is known")
    if not isinstance(payload, str | bytes) or len(payload) > MAX_MESSAGE_BYTES:
        raise NoticeError(f"a message is raw text or bytes of at most {MAX_MESSAGE_BYTES}")
    try:
        text = payload.decode("utf-8") if isinstance(payload, bytes) else payload
        data = json.loads(text, parse_float=_no_number, parse_constant=_no_number, object_pairs_hook=_no_duplicates)
    except NoticeError:
        raise
    except (ValueError, RecursionError):
        raise NoticeError("not valid JSON") from None
    kline = data.get("k") if isinstance(data, dict) else None
    if not isinstance(kline, dict):
        raise NoticeError("not a kline message")
    _flat(data, skip="k")
    _flat(kline)
    if data.get("e") != "kline":
        raise NoticeError("unknown event type")
    if data.get("s") != symbol or kline.get("s") != symbol:
        raise NoticeError("message for another symbol")
    if kline.get("i") != timeframe.value:
        raise NoticeError("message for another timeframe")
    closed = kline.get("x")
    if type(closed) is not bool:
        raise NoticeError("the closed flag must be true or false")
    opened = _time(kline.get("t"), "open time")
    close = _time(kline.get("T"), "close time")
    if not timeframe.is_aligned(opened) or close != opened + timeframe.duration_ms - 1:
        raise NoticeError("open and close time do not fit the timeframe grid")
    return KlineNotice(exchange, symbol, timeframe, opened, close, _time(data.get("E"), "event time"), closed)
