"""A private binding seal for the HTTP client (M2-C8f-C-B). It lifts NOTHING.

The HTTP client's public constructor accepts only httpx.MockTransport, and it still does when an seal is supplied: this
slice adds the shape of the boundary (what a future capability session must prove), not a way across it. A real
transport branch belongs to the separate activation slice, after its own review and owner decision.

A seal is evidence that ONE module (the capability gate module, which alone knows the exact gate type) minted it
for one exact gate, capability, policy hash, host, endpoint set and HttpPolicy. It carries no credential, URL, Boolean,
database object or permission: permission still comes only from the database, checked by the gate on every attempt.
A private Python type resists accidents. It does not resist code in the same process that wants to forge one.
This module imports no database, gate, HTTP or provider code at run time, so Transport can import it.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # Transport imports this module, so the import is for the type checker only
    from tradeplat.market_data.providers.http import HttpPolicy

_SEAL = object()  # only the minting module imports this: a bare constructor call without it is refused


@dataclass(frozen=True, kw_only=True, slots=True)
class CapabilityBindingSeal:
    capability: str
    policy_hash: str
    host: str
    endpoints: tuple[str, ...]
    http_policy: HttpPolicy
    gate: object = field(repr=False, compare=False)  # compared by identity in Transport, never by value
    seal: object = field(repr=False, compare=False)

    def __post_init__(self) -> None:
        if self.seal is not _SEAL:
            raise TypeError("a binding seal can only be minted by the capability gate module")
        if not isinstance(self.endpoints, tuple) or not all(isinstance(e, str) for e in self.endpoints):
            raise TypeError("endpoints must be a tuple of text")
        params = getattr(type(self.http_policy), "__dataclass_params__", None)
        if params is None or not params.frozen or isinstance(self.http_policy, type):
            raise TypeError("the client policy must be an instance of a frozen dataclass")
