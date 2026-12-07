"""The ONLY Binance endpoints this application may call, with their documented request weights.

All four are public market-data GETs. This table is the single source of truth: the transport refuses any other path.
Weights follow Binance's published Spot REST documentation (klines 2, exchangeInfo 20, time 1, ticker/24hr 2 for up
to 20 symbols); they are charged to our local budget at the documented value even if Binance later makes a
successful call cheaper, which only makes us more cautious.
"""
import json
from collections.abc import Mapping

from tradeplat.market_data.providers.http import WeightFn

ALLOWED_HOSTS = frozenset({"data-api.binance.vision", "api.binance.com"})
DEFAULT_BASE_URL = "https://data-api.binance.vision"  # market-data-only host; api.binance.com must be chosen explicitly
SOURCE = "binance:spot:rest"

TIME = "/api/v3/time"
EXCHANGE_INFO = "/api/v3/exchangeInfo"
KLINES = "/api/v3/klines"
TICKER_24H = "/api/v3/ticker/24hr"

KLINE_LIMIT = 1000  # documented maximum rows per klines request
MAX_SYMBOLS_PER_REQUEST = 20  # keeps ticker/24hr at its cheapest weight tier; exchangeInfo uses the same cap


def _symbol_count(query: Mapping[str, str]) -> int:
    raw = query.get("symbols")
    if raw is None:
        raise ValueError("an explicit `symbols` list is required: fetching everything is not supported")
    count = len(json.loads(raw))
    if not 1 <= count <= MAX_SYMBOLS_PER_REQUEST:
        raise ValueError(f"between 1 and {MAX_SYMBOLS_PER_REQUEST} symbols per request, got {count}")
    return count


def _exchange_info_weight(query: Mapping[str, str]) -> int:
    _symbol_count(query)
    return 20


def _ticker_weight(query: Mapping[str, str]) -> int:
    _symbol_count(query)
    return 2  # the 1-20 symbol tier


def _klines_weight(query: Mapping[str, str]) -> int:
    if not {"symbol", "interval", "startTime", "endTime", "limit"} <= query.keys():
        raise ValueError("klines needs symbol, interval, startTime, endTime and limit: open-ended fetches are refused")
    return 2


ENDPOINTS: dict[str, WeightFn] = {
    TIME: lambda query: 1,
    EXCHANGE_INFO: _exchange_info_weight,
    KLINES: _klines_weight,
    TICKER_24H: _ticker_weight,
}
