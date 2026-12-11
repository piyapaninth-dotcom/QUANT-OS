"""Asset metadata for the reviewed assets (M2-C6b-3): one request, one strict parse. Offline use only.

The request shape (path and `synthetic_*` parameter names) is invented for scripted tests and is NOT the CoinGecko API.
The result is informational research context. It is never a price, a trading rule or a risk input.
"""
import logging
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any, Protocol

from tradeplat.market_data.providers.coingecko.models import AssetMetadata
from tradeplat.market_data.providers.coingecko.parsing import (
    MetadataCode,
    MetadataError,
    ParsedMetadata,
    _check_requested,
    parse_asset_metadata,
)

log = logging.getLogger(__name__)

SYNTHETIC_SOURCE = "coingecko:synthetic-offline"


class Reply(Protocol):
    @property
    def data(self) -> Any: ...


class RawGetter(Protocol):
    def get_json(self, path: str, params: Mapping[str, str | int] | None = None) -> Reply: ...


class CoinGeckoMetadataAdapter:
    def __init__(self, http: RawGetter, *, path: str) -> None:
        self._http, self._path = http, path

    def asset_metadata(self, assets: Sequence[str], *, observed_at: datetime) -> tuple[AssetMetadata, ...]:
        """The items only, in the requested order. Supply warnings are logged."""
        return self.asset_metadata_with_warnings(assets, observed_at=observed_at).items

    def asset_metadata_with_warnings(self, assets: Sequence[str], *, observed_at: datetime) -> ParsedMetadata:
        """Items and supply warnings from one request. Invalid input is refused before it; failures are never empty."""
        wanted = _check_requested(assets)  # the parser's own rule: mapped, unique, 1 to 20, not a bare string
        if not isinstance(observed_at, datetime) or observed_at.tzinfo is None:
            raise MetadataError(MetadataCode.BAD_REQUEST, "observed_at must be a timezone-aware datetime")
        reply = self._http.get_json(self._path, {"synthetic_ids": ",".join(ref.coin_id for _, ref in wanted),
                                                 "synthetic_currency": "usd"})
        parsed = parse_asset_metadata(reply.data, [asset for asset, _ in wanted], observed_at, source=SYNTHETIC_SOURCE)
        for warning in parsed.warnings:
            log.warning("metadata quality: %s %s (%s)", warning.asset, warning.code.value, warning.detail)
        return parsed
