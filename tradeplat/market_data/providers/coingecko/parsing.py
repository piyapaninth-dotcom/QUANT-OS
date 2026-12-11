"""Strict, pure parsing of a CoinGecko-style markets reply into `AssetMetadata`.

Input is RAW JSON text or bytes: numbers are parsed straight into Decimal, so no float is ever created. A value that is
already a Python float is refused. There is no clock, no network and no storage here; the caller supplies the
observation time. Fail closed: any malformed, ambiguous, non-finite or unexpected content rejects the whole reply.
Unrelated extra fields are ignored; every field that is read is validated.

Supply relationships that look wrong (maximum below circulating, and so on) are third-party data-quality noise: they are
reported as typed warnings and never repaired, and the values are returned exactly as received.
"""
import json
import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from enum import StrEnum
from typing import Any

from pydantic import ValidationError

from tradeplat.market_data.providers.coingecko.mapping import CoinRef, coin_for
from tradeplat.market_data.providers.coingecko.models import AssetMetadata

MAX_PAYLOAD_BYTES = 1_000_000
MAX_ASSETS = 20
FUTURE_TOLERANCE = timedelta(minutes=5)  # a provider time later than observed_at + this is rejected
SOURCE = "coingecko:coins-markets"
_MAX_ADJUSTED = 30  # decimal magnitude limit: keeps every stored number small and printable
_MAX_EXPONENT = 30
_MAX_RANK = 1_000_000_000

_ASSET = re.compile(r"[A-Z0-9]{2,20}")
_COIN_ID = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
_SYMBOL = re.compile(r"[A-Za-z0-9]{1,20}")
_SOURCE = re.compile(r"[ -~]{1,64}")
# ASCII digits only ([0-9], not the Unicode-aware class), an explicit UTC offset, at most microsecond precision.
_TIME = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?(?:Z|[+-][0-9]{2}:[0-9]{2})")
_REQUIRED = ("id", "symbol", "market_cap", "market_cap_rank", "circulating_supply", "total_supply", "max_supply",
             "last_updated")


class MetadataCode(StrEnum):
    BAD_REQUEST = "BAD_REQUEST"
    UNMAPPED_ASSET = "UNMAPPED_ASSET"
    PAYLOAD_TOO_LARGE = "PAYLOAD_TOO_LARGE"
    MALFORMED_JSON = "MALFORMED_JSON"
    DUPLICATE_KEY = "DUPLICATE_KEY"
    NON_FINITE_NUMBER = "NON_FINITE_NUMBER"
    BAD_SHAPE = "BAD_SHAPE"
    MISSING_FIELD = "MISSING_FIELD"
    BAD_VALUE = "BAD_VALUE"
    BAD_TIME = "BAD_TIME"
    FUTURE_TIME = "FUTURE_TIME"
    UNEXPECTED_ID = "UNEXPECTED_ID"
    DUPLICATE_ID = "DUPLICATE_ID"
    SYMBOL_MISMATCH = "SYMBOL_MISMATCH"
    MISSING_ASSET = "MISSING_ASSET"


class QualityCode(StrEnum):
    MAX_SUPPLY_BELOW_CIRCULATING = "MAX_SUPPLY_BELOW_CIRCULATING"
    TOTAL_SUPPLY_BELOW_CIRCULATING = "TOTAL_SUPPLY_BELOW_CIRCULATING"
    MAX_SUPPLY_BELOW_TOTAL = "MAX_SUPPLY_BELOW_TOTAL"


class MetadataError(ValueError):
    def __init__(self, code: MetadataCode, detail: str) -> None:
        super().__init__(f"{code.value}: {detail}")
        self.code = code
        self.detail = detail


@dataclass(frozen=True)
class DataQualityWarning:
    asset: str
    code: QualityCode
    detail: str


@dataclass(frozen=True)
class ParsedMetadata:
    items: tuple[AssetMetadata, ...]  # in the order the assets were requested
    warnings: tuple[DataQualityWarning, ...]


def _refuse_constant(name: str) -> Any:
    raise MetadataError(MetadataCode.NON_FINITE_NUMBER, f"JSON constant {name} is not allowed")


def _no_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise MetadataError(MetadataCode.DUPLICATE_KEY, f"duplicate JSON key {key!r}")
        out[key] = value
    return out


def _decode(payload: object) -> Any:
    if isinstance(payload, bytes):
        if len(payload) > MAX_PAYLOAD_BYTES:
            raise MetadataError(MetadataCode.PAYLOAD_TOO_LARGE, f"more than {MAX_PAYLOAD_BYTES} bytes")
        try:
            text = payload.decode("utf-8")
        except UnicodeDecodeError:
            raise MetadataError(MetadataCode.MALFORMED_JSON, "the payload is not valid UTF-8") from None
    elif isinstance(payload, str):
        if len(payload.encode("utf-8", "surrogatepass")) > MAX_PAYLOAD_BYTES:
            raise MetadataError(MetadataCode.PAYLOAD_TOO_LARGE, f"more than {MAX_PAYLOAD_BYTES} bytes")
        text = payload
    else:
        raise MetadataError(MetadataCode.BAD_REQUEST, "the payload must be raw JSON text or bytes, not decoded data")
    try:
        return json.loads(text, parse_float=Decimal, parse_constant=_refuse_constant,
                          object_pairs_hook=_no_duplicate_keys)
    except MetadataError:
        raise
    except (ValueError, RecursionError, ArithmeticError):
        raise MetadataError(MetadataCode.MALFORMED_JSON, "the payload is not valid JSON") from None


def _check_requested(requested: object) -> list[tuple[str, CoinRef]]:
    if isinstance(requested, str | bytes) or not isinstance(requested, Sequence):
        raise MetadataError(MetadataCode.BAD_REQUEST, "requested assets must be a list of asset codes")
    if not 1 <= len(requested) <= MAX_ASSETS:
        raise MetadataError(MetadataCode.BAD_REQUEST, f"between 1 and {MAX_ASSETS} assets per reply")
    out: list[tuple[str, CoinRef]] = []
    seen: set[str] = set()
    for asset in requested:
        if not isinstance(asset, str) or not _ASSET.fullmatch(asset):
            raise MetadataError(MetadataCode.BAD_REQUEST, "an asset must be 2-20 characters of A-Z and 0-9")
        if asset in seen:
            raise MetadataError(MetadataCode.BAD_REQUEST, f"asset {asset} requested twice")
        seen.add(asset)
        ref = coin_for(asset)
        if ref is None:
            raise MetadataError(MetadataCode.UNMAPPED_ASSET, f"{asset} has no reviewed provider mapping")
        out.append((asset, ref))
    return out


def _number(value: Any, name: str) -> Decimal | None:
    """None stays None. A JSON integer or a Decimal from raw text is accepted; float and bool are refused."""
    if value is None:
        return None
    if isinstance(value, bool) or isinstance(value, float) or not isinstance(value, int | Decimal):
        raise MetadataError(MetadataCode.BAD_VALUE, f"{name} must be a JSON number or null")
    number = Decimal(value) if isinstance(value, int) else value
    exponent = number.as_tuple().exponent
    if (not number.is_finite() or not isinstance(exponent, int) or abs(exponent) > _MAX_EXPONENT
            or (number != 0 and number.adjusted() > _MAX_ADJUSTED)):
        raise MetadataError(MetadataCode.BAD_VALUE, f"{name} is outside the accepted numeric range")
    if number < 0:
        raise MetadataError(MetadataCode.BAD_VALUE, f"{name} must not be negative")
    return number


def _rank(value: Any) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= _MAX_RANK:
        raise MetadataError(MetadataCode.BAD_VALUE, "market_cap_rank must be a positive integer or null")
    return value


def _time(value: Any, observed_at: datetime) -> datetime:
    if not isinstance(value, str) or not _TIME.fullmatch(value):
        raise MetadataError(MetadataCode.BAD_TIME, "last_updated must be ISO-8601 with an explicit UTC offset")
    try:
        moment = datetime.fromisoformat(value).astimezone(UTC)
    except ValueError:
        raise MetadataError(MetadataCode.BAD_TIME, "last_updated is not a valid date and time") from None
    if moment > observed_at + FUTURE_TOLERANCE:
        raise MetadataError(MetadataCode.FUTURE_TIME, "last_updated is later than the observation time allows")
    return moment


def _warnings(asset: str, circulating: Decimal | None, total: Decimal | None,
              maximum: Decimal | None) -> list[DataQualityWarning]:
    found: list[DataQualityWarning] = []
    if circulating is not None and maximum is not None and maximum < circulating:
        found.append(DataQualityWarning(asset, QualityCode.MAX_SUPPLY_BELOW_CIRCULATING,
                                        "max_supply is below circulating_supply"))
    if circulating is not None and total is not None and total < circulating:
        found.append(DataQualityWarning(asset, QualityCode.TOTAL_SUPPLY_BELOW_CIRCULATING,
                                        "total_supply is below circulating_supply"))
    if total is not None and maximum is not None and maximum < total:
        found.append(DataQualityWarning(asset, QualityCode.MAX_SUPPLY_BELOW_TOTAL, "max_supply is below total_supply"))
    return found


def parse_asset_metadata(payload: str | bytes, requested: Sequence[str], observed_at: datetime, *,
                         source: str = SOURCE) -> ParsedMetadata:
    """Parse a raw markets reply for exactly the requested, mapped assets. Raises MetadataError on any problem."""
    wanted = _check_requested(requested)
    if not isinstance(observed_at, datetime) or observed_at.tzinfo is None:
        raise MetadataError(MetadataCode.BAD_REQUEST, "observed_at must be a timezone-aware datetime")
    if not isinstance(source, str) or not _SOURCE.fullmatch(source):
        raise MetadataError(MetadataCode.BAD_REQUEST, "source must be 1-64 printable ASCII characters")
    observed = observed_at.astimezone(UTC)
    data = _decode(payload)
    if not isinstance(data, list) or not all(isinstance(row, dict) for row in data):
        raise MetadataError(MetadataCode.BAD_SHAPE, "the reply must be a JSON list of objects")
    by_id = {ref.coin_id: (asset, ref) for asset, ref in wanted}
    rows: dict[str, dict[str, Any]] = {}
    for row in data:
        coin_id = row.get("id")
        if not isinstance(coin_id, str) or not _COIN_ID.fullmatch(coin_id) or len(coin_id) > 64:
            raise MetadataError(MetadataCode.BAD_VALUE, "id must be a plain provider coin id")
        if coin_id not in by_id:
            raise MetadataError(MetadataCode.UNEXPECTED_ID, f"the reply contains {coin_id!r}, which was not requested")
        if coin_id in rows:
            raise MetadataError(MetadataCode.DUPLICATE_ID, f"{coin_id!r} appears twice in the reply")
        rows[coin_id] = row
    items: list[AssetMetadata] = []
    warnings: list[DataQualityWarning] = []
    for asset, ref in wanted:
        row = rows.get(ref.coin_id)
        if row is None:
            raise MetadataError(MetadataCode.MISSING_ASSET, f"the reply has no entry for {asset}")
        missing = [k for k in _REQUIRED if k not in row]
        if missing:
            raise MetadataError(MetadataCode.MISSING_FIELD, f"{asset}: missing {', '.join(missing)}")
        symbol = row["symbol"]
        if not isinstance(symbol, str) or not _SYMBOL.fullmatch(symbol):
            raise MetadataError(MetadataCode.BAD_VALUE, f"{asset}: symbol must be a plain ASCII symbol")
        if symbol.lower() != ref.symbol:
            raise MetadataError(MetadataCode.SYMBOL_MISMATCH, f"{asset}: the provider echoed {symbol!r}")
        circulating = _number(row["circulating_supply"], "circulating_supply")
        total = _number(row["total_supply"], "total_supply")
        maximum = _number(row["max_supply"], "max_supply")
        try:
            items.append(AssetMetadata(
                asset=asset, provider_coin_id=ref.coin_id, provider_symbol=symbol,
                market_cap_usd=_number(row["market_cap"], "market_cap"), market_cap_rank=_rank(row["market_cap_rank"]),
                circulating_supply=circulating, total_supply=total, max_supply=maximum,
                provider_last_updated=_time(row["last_updated"], observed), source=source, observed_at=observed))
        except ValidationError:
            raise MetadataError(MetadataCode.BAD_VALUE, f"{asset}: a value failed validation") from None
        warnings.extend(_warnings(asset, circulating, total, maximum))
    return ParsedMetadata(tuple(items), tuple(warnings))
