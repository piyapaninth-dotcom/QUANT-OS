"""Binance JSON -> canonical models. Pure functions: no network, no clock, no database.

Everything Binance-specific about response shapes lives here. The rules are strict on purpose:
  * a price or quantity must be a JSON *string* of plain digits (no exponent, no spaces, no `_`, no NaN): it becomes
    a `Decimal` straight from the text, never through a float;
  * a kline row has exactly 12 fields; any problem in any row rejects the WHOLE page (`MalformedResponse`);
  * nothing is silently skipped or repaired. Duplicates and out-of-order rows are NOT judged here: they are passed
    on in arrival order and `normalize_batch` decides.
"""
import re
from collections.abc import Mapping, Sequence
from datetime import datetime
from decimal import Decimal
from typing import Any

from pydantic import ValidationError

from tradeplat.core.timeframes import Timeframe
from tradeplat.market_data.models import Candle, Exchange, SymbolInfo, Ticker
from tradeplat.market_data.providers.base import (
    MalformedResponse,
    SymbolRejection,
    SymbolsResult,
    UnsupportedSymbol,
)
from tradeplat.market_data.providers.binance import endpoints

KLINE_FIELDS = 12
_PLAIN_DECIMAL = re.compile(r"-?[0-9]{1,40}(\.[0-9]{1,40})?")  # not \d: that matches non-ASCII digits too


def _bad(endpoint: str, message: str) -> MalformedResponse:
    return MalformedResponse(message, endpoint=endpoint)


def decimal(value: Any, what: str, endpoint: str) -> Decimal:
    if not isinstance(value, str) or not _PLAIN_DECIMAL.fullmatch(value):
        raise _bad(endpoint, f"{what} is not a plain decimal string")
    return Decimal(value)


def integer(value: Any, what: str, endpoint: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise _bad(endpoint, f"{what} is not an integer")
    return value


def text(value: Any, what: str, endpoint: str) -> str:
    if not isinstance(value, str) or not value:
        raise _bad(endpoint, f"{what} is not a non-empty string")
    return value


# --- klines ---

def parse_kline_row(row: Any, *, symbol: str, timeframe: Timeframe, fetched_at: datetime) -> Candle:
    ep = endpoints.KLINES
    if not isinstance(row, list) or len(row) != KLINE_FIELDS:
        raise _bad(ep, f"a kline row must be a list of exactly {KLINE_FIELDS} fields")
    open_time = integer(row[0], "open time", ep)
    close_time = integer(row[6], "close time", ep)
    trades = integer(row[8], "trade count", ep)
    for index, name in ((9, "taker buy base volume"), (10, "taker buy quote volume")):
        decimal(row[index], name, ep)  # not used, but a malformed one means the format changed
    text(row[11], "unused field", ep)
    try:
        return Candle(
            exchange=Exchange.BINANCE, symbol=symbol, timeframe=timeframe, open_time_ms=open_time,
            open=decimal(row[1], "open", ep), high=decimal(row[2], "high", ep), low=decimal(row[3], "low", ep),
            close=decimal(row[4], "close", ep), volume=decimal(row[5], "volume", ep),
            quote_volume=decimal(row[7], "quote volume", ep), trade_count=trades, provider_close_time_ms=close_time,
            source=endpoints.SOURCE, fetched_at=fetched_at,
        )
    except ValidationError as exc:
        raise _bad(ep, f"row does not fit the canonical candle ({exc.error_count()} problem(s))") from exc


def parse_klines(payload: Any, *, symbol: str, timeframe: Timeframe, fetched_at: datetime) -> list[Candle]:
    if not isinstance(payload, list):
        raise _bad(endpoints.KLINES, "klines reply is not a list")
    return [parse_kline_row(row, symbol=symbol, timeframe=timeframe, fetched_at=fetched_at) for row in payload]


# --- tickers ---

def parse_tickers(payload: Any, *, requested: Sequence[str], fetched_at: datetime) -> tuple[Ticker, ...]:
    ep = endpoints.TICKER_24H
    if not isinstance(payload, list) or not all(isinstance(item, dict) for item in payload):
        raise _bad(ep, "ticker reply is not a list of objects")
    by_symbol: dict[str, dict[str, Any]] = {}
    for item in payload:
        name = text(item.get("symbol"), "symbol", ep)
        if name in by_symbol:
            raise _bad(ep, f"symbol {name} appears twice")
        by_symbol[name] = item
    if set(by_symbol) != set(requested):
        raise _bad(ep, "the reply does not contain exactly the requested symbols")
    out: list[Ticker] = []
    for name in requested:
        item = by_symbol[name]
        try:
            out.append(Ticker(
                exchange=Exchange.BINANCE, symbol=name,
                last_price=decimal(item.get("lastPrice"), "lastPrice", ep),
                bid=decimal(item.get("bidPrice"), "bidPrice", ep), ask=decimal(item.get("askPrice"), "askPrice", ep),
                volume_24h=decimal(item.get("volume"), "volume", ep),
                quote_volume_24h=decimal(item.get("quoteVolume"), "quoteVolume", ep),
                price_change_pct_24h=decimal(item.get("priceChangePercent"), "priceChangePercent", ep),
                exchange_time_ms=integer(item.get("closeTime"), "closeTime", ep),  # end of the 24h window, not "now"
                source=endpoints.SOURCE, fetched_at=fetched_at,
            ))
        except ValidationError as exc:
            raise _bad(ep, f"{name} does not fit the canonical ticker ({exc.error_count()} problem(s))") from exc
    return tuple(out)


# --- exchange information ---

def _filters(entry: Mapping[str, Any], symbol: str, ep: str) -> dict[str, dict[str, Any]] | str:
    """The filters keyed by type, or a rejection reason if a type repeats."""
    raw = entry.get("filters")
    if not isinstance(raw, list) or not all(isinstance(f, dict) for f in raw):
        raise _bad(ep, f"{symbol}: filters is not a list of objects")
    out: dict[str, dict[str, Any]] = {}
    for f in raw:
        kind = text(f.get("filterType"), "filterType", ep)
        if kind in out:
            return f"duplicate_filter_{kind}"
        out[kind] = f
    return out


def _symbol_info(entry: Mapping[str, Any], fetched_at: datetime, ep: str) -> SymbolInfo | SymbolRejection:
    symbol = text(entry.get("symbol"), "symbol", ep)
    status = text(entry.get("status"), f"{symbol} status", ep)
    spot_allowed = entry.get("isSpotTradingAllowed")
    if not isinstance(spot_allowed, bool):
        raise _bad(ep, f"{symbol}: isSpotTradingAllowed is not a boolean")
    base, quote = text(entry.get("baseAsset"), "baseAsset", ep), text(entry.get("quoteAsset"), "quoteAsset", ep)
    filters = _filters(entry, symbol, ep)
    if isinstance(filters, str):
        return SymbolRejection(symbol, filters)
    notional = filters.get("NOTIONAL") or filters.get("MIN_NOTIONAL")
    price, lot = filters.get("PRICE_FILTER"), filters.get("LOT_SIZE")
    if price is None:
        return SymbolRejection(symbol, "missing_PRICE_FILTER")
    if lot is None:
        return SymbolRejection(symbol, "missing_LOT_SIZE")
    if notional is None:
        return SymbolRejection(symbol, "missing_NOTIONAL_filter")
    try:
        info = SymbolInfo(
            exchange=Exchange.BINANCE, symbol=symbol, base_asset=base, quote_asset=quote,
            is_trading=status == "TRADING" and spot_allowed,
            tick_size=decimal(price.get("tickSize"), "tickSize", ep),
            step_size=decimal(lot.get("stepSize"), "stepSize", ep),
            min_qty=decimal(lot.get("minQty"), "minQty", ep), max_qty=decimal(lot.get("maxQty"), "maxQty", ep),
            min_notional=decimal(notional.get("minNotional"), "minNotional", ep),
            source=endpoints.SOURCE, fetched_at=fetched_at,
        )
        info.to_rules()  # the risk engine's own validation: tick, step, quantities and notional must be usable
        if info.min_qty > info.max_qty:  # SymbolRules does not compare them; a symbol like that cannot be traded
            return SymbolRejection(symbol, "invalid_filters")
    except ValueError:  # pydantic's ValidationError is one
        return SymbolRejection(symbol, "invalid_filters")
    return info


def parse_exchange_info(payload: Any, *, requested: Sequence[str], fetched_at: datetime) -> SymbolsResult:
    ep = endpoints.EXCHANGE_INFO
    if not isinstance(payload, dict) or not isinstance(payload.get("symbols"), list):
        raise _bad(ep, "exchange information reply has no `symbols` list")
    entries = payload["symbols"]
    if not all(isinstance(e, dict) for e in entries):
        raise _bad(ep, "a symbols entry is not an object")
    names = [text(e.get("symbol"), "symbol", ep) for e in entries]
    if len(set(names)) != len(names):
        raise _bad(ep, "a symbol appears twice")
    if extra := sorted(set(names) - set(requested)):
        raise _bad(ep, f"symbols that were not requested came back: {extra}")
    if missing := [s for s in requested if s not in names]:
        raise UnsupportedSymbol(f"the exchange did not return {missing}", endpoint=ep)
    by_name = dict(zip(names, entries, strict=True))
    infos: list[SymbolInfo] = []
    rejected: list[SymbolRejection] = []
    for name in requested:
        result = _symbol_info(by_name[name], fetched_at, ep)
        if isinstance(result, SymbolRejection):
            rejected.append(result)
        else:
            infos.append(result)
    return SymbolsResult(tuple(infos), tuple(rejected))
