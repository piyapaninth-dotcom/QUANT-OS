"""One canonical text form for hashing: JSON with sorted keys, no spaces, Decimals as plain canonical text.

Floats must be finite and are written with repr (shortest round-trip text), so equal values always hash equally.
Nothing here depends on the built-in hash function, randomness or a clock.
"""
import hashlib
import json
import math
from decimal import Decimal
from enum import Enum
from typing import Any

from tradeplat.core.decimals import canonical_text


def _plain(value: Any) -> Any:
    if value is None or isinstance(value, bool | str):
        return value
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("non-finite float cannot be serialized")
        return {"f": repr(value)}
    if isinstance(value, Decimal):
        return {"d": canonical_text(value)}
    if isinstance(value, tuple | list):
        return [_plain(v) for v in value]
    if isinstance(value, dict):
        return {str(k): _plain(v) for k, v in value.items()}
    if hasattr(value, "__dataclass_fields__"):
        return {name: _plain(getattr(value, name)) for name in value.__dataclass_fields__}
    raise TypeError(f"cannot serialize {type(value).__name__}")


def canonical_json(value: Any) -> str:
    return json.dumps(_plain(value), sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def sha256_hex(value: Any) -> str:
    return hashlib.sha256(canonical_json(value).encode("ascii")).hexdigest()
