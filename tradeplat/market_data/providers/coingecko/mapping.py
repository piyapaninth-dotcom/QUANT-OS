"""The reviewed Binance base asset to CoinGecko coin id mapping.

PROVISIONAL: these entries are a reviewed configuration choice, not facts discovered from the provider, and have not
been verified against official provider evidence. Unknown assets stay unmapped: there is no ticker search, no fuzzy
matching and no automatic discovery. A change to this table is an ordinary reviewed code change.
"""
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from types import MappingProxyType

_ASSET = re.compile(r"[A-Z0-9]{2,20}")
_COIN_ID = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
_SYMBOL = re.compile(r"[a-z0-9]{1,20}")


@dataclass(frozen=True)
class CoinRef:
    coin_id: str  # the provider's id, e.g. "bitcoin"
    symbol: str  # the lower-case symbol the provider is expected to echo, e.g. "btc"


def build_mapping(pairs: Iterable[tuple[str, CoinRef]]) -> Mapping[str, CoinRef]:
    """Validate and freeze a mapping. Raises ValueError on a bad key, a duplicate asset or a duplicate coin id."""
    out: dict[str, CoinRef] = {}
    ids: set[str] = set()
    for asset, ref in pairs:
        if not _ASSET.fullmatch(asset):
            raise ValueError(f"asset {asset!r} must be 2-20 characters of A-Z and 0-9")
        if not (_COIN_ID.fullmatch(ref.coin_id) and len(ref.coin_id) <= 64 and _SYMBOL.fullmatch(ref.symbol)):
            raise ValueError(f"invalid provider reference for {asset}")
        if asset in out:
            raise ValueError(f"duplicate asset {asset}")
        if ref.coin_id in ids:
            raise ValueError(f"duplicate coin id {ref.coin_id}")
        out[asset] = ref
        ids.add(ref.coin_id)
    return MappingProxyType(out)


ASSET_MAP = build_mapping([("BTC", CoinRef("bitcoin", "btc")), ("ETH", CoinRef("ethereum", "eth"))])


def coin_for(asset: object) -> CoinRef | None:
    """The reviewed reference for a base asset, or None when it is unmapped (never a guess)."""
    return ASSET_MAP.get(asset) if isinstance(asset, str) else None
