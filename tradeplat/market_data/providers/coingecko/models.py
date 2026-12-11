"""The canonical asset-metadata record. Informational research context, not a price and not an executable quote."""
from pydantic import Field

from tradeplat.market_data.models import Frozen, PlainDecimal, UtcDatetime


class AssetMetadata(Frozen):
    """What a metadata provider says about one asset, at one observation.

    `market_cap_usd` is the provider's own USD figure: approximate, unverifiable by us, and never a USDT price.
    Nullable fields stay None when the provider sends null; nothing is guessed or filled in.
    """
    asset: str = Field(pattern=r"^[A-Z0-9]{2,20}$")  # the exchange base asset, e.g. BTC
    provider_coin_id: str = Field(pattern=r"^[a-z0-9]+(?:-[a-z0-9]+)*$", max_length=64)
    provider_symbol: str = Field(pattern=r"^[A-Za-z0-9]{1,20}$")  # as echoed by the provider
    market_cap_usd: PlainDecimal | None = Field(ge=0)
    market_cap_rank: int | None = Field(ge=1)
    circulating_supply: PlainDecimal | None = Field(ge=0)
    total_supply: PlainDecimal | None = Field(ge=0)
    max_supply: PlainDecimal | None = Field(ge=0)
    provider_last_updated: UtcDatetime  # the provider's claim, not our observation
    source: str = Field(min_length=1, max_length=64, pattern=r"^[ -~]+$")
    observed_at: UtcDatetime  # supplied by the caller
