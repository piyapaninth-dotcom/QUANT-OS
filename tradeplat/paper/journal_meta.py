"""Structured journal evidence for ledger entries (M5-G3-B). Pure: it does not import the ledger.

An entry may carry `meta`, a tuple of (name, text) pairs: names sorted and unique, every value a canonical string
(numbers through core.decimals.canonical_text, never 1.0 / 1E+1 / -0), so the evidence has exactly one byte form. The
journal replay (G3-D) reads this instead of parsing memo text, and recomputes every amount itself: this module only says
whether the evidence is well formed. It does NOT check that amounts are economically right.

Four layers, kept apart: (1) generic structure, (2) the key set for the entry kind, (3) the value rules, and later
(4) economic replay, which lives elsewhere. Limits come from the schema (fixed key sets, 64-hex fingerprints, the
NUMERIC(38,18) range); identifier length is deliberately not limited here (a persistence concern, deferred).
"""
import re
from decimal import Decimal, InvalidOperation

from tradeplat.core.decimals import canonical_text, fits_exact_decimal
from tradeplat.paper.bars import _SYMBOL  # the one symbol form the paper exchange accepts
from tradeplat.strategies.canonical import sha256_hex  # pure helper; extract to core if more modules need it

JOURNAL_SCHEMA = "journal/v1"
_FINGERPRINT = re.compile(r"[0-9a-f]{64}")
_MAX_NUMBER_TEXT = 40  # sign + 20 integer digits + point + 18 fraction digits: the NUMERIC(38,18) canonical maximum

_DEPOSIT_KEYS = frozenset({"amount", "kind", "policy_fingerprint", "schema"})
_BUY_KEYS = frozenset({"bar_key", "fee", "fill_id", "gross", "kind", "lifecycle_id", "order_id", "policy_fingerprint",
                       "price", "qty", "schema", "side", "symbol"})
_SELL_KEYS = _BUY_KEYS | {"allocated_entry_fee", "removed_cost"}
_POSITIVE = ("amount", "qty", "price", "gross")
_NON_NEGATIVE = ("fee", "removed_cost", "allocated_entry_fee")
_TEXT = ("bar_key", "fill_id", "lifecycle_id", "order_id")


class JournalMetaError(ValueError):
    """The journal evidence of an entry is malformed. Messages are fixed text and never echo the offered values."""


def _number(text: str, *, positive: bool) -> None:
    if len(text) > _MAX_NUMBER_TEXT:
        raise JournalMetaError("journal number is not a canonical representable decimal")
    try:
        value = Decimal(text)
    except InvalidOperation:
        raise JournalMetaError("journal number is not a canonical representable decimal") from None
    if not fits_exact_decimal(value) or canonical_text(value) != text:  # range first: huge exponents print slowly
        raise JournalMetaError("journal number is not a canonical representable decimal")
    if value < 0 or (positive and value == 0):
        raise JournalMetaError("journal number has the wrong sign")


def validate_meta(entry_id: str, meta: tuple[tuple[str, str], ...]) -> None:
    """Raise JournalMetaError unless `meta` is well-formed journal/v1 evidence for the entry `entry_id`."""
    if not isinstance(meta, tuple) or not all(
            isinstance(p, tuple) and len(p) == 2 and isinstance(p[0], str) and isinstance(p[1], str) for p in meta):
        raise JournalMetaError("journal evidence must be a tuple of (name, text) pairs")
    names = [n for n, _ in meta]
    if any(a >= b for a, b in zip(names, names[1:], strict=False)):  # strictly increasing: sorted and unique
        raise JournalMetaError("journal evidence names must be sorted and unique")
    d = dict(meta)
    if d.get("schema") != JOURNAL_SCHEMA:
        raise JournalMetaError("journal evidence schema is not supported")
    if d.get("kind") == "deposit":
        required = _DEPOSIT_KEYS
    elif d.get("kind") == "fill" and d.get("side") == "BUY":
        required = _BUY_KEYS
    elif d.get("kind") == "fill" and d.get("side") == "SELL":
        required = _SELL_KEYS
    else:
        raise JournalMetaError("journal evidence kind or side is not supported")
    if set(d) != required:
        raise JournalMetaError("journal evidence does not have the required keys")
    for name in _POSITIVE:
        if name in d:
            _number(d[name], positive=True)
    for name in _NON_NEGATIVE:
        if name in d:
            _number(d[name], positive=False)
    if not _FINGERPRINT.fullmatch(d["policy_fingerprint"]):
        raise JournalMetaError("journal policy fingerprint is not valid")
    if d["kind"] == "fill":
        if not _SYMBOL.fullmatch(d["symbol"]):
            raise JournalMetaError("journal symbol is not valid")
        if not all(d[name] for name in _TEXT):
            raise JournalMetaError("journal identifiers must not be empty")
        if d["fill_id"] != entry_id:
            raise JournalMetaError("journal fill id must equal the entry id")


def _pairs(values: dict[str, str]) -> tuple[tuple[str, str], ...]:
    return tuple(sorted(values.items()))


def deposit_meta(*, amount: Decimal, policy_fingerprint: str) -> tuple[tuple[str, str], ...]:
    return _pairs({"schema": JOURNAL_SCHEMA, "kind": "deposit", "amount": canonical_text(amount),
                   "policy_fingerprint": policy_fingerprint})


def fill_meta(*, fill_id: str, order_id: str, lifecycle_id: str, symbol: str, side: str, qty: Decimal, price: Decimal,
              gross: Decimal, fee: Decimal, bar_key: str, policy_fingerprint: str, removed_cost: Decimal | None = None,
              allocated_entry_fee: Decimal | None = None) -> tuple[tuple[str, str], ...]:
    """Evidence for one fill. A SELL needs removed_cost and allocated_entry_fee; a BUY must not carry them."""
    values = {"schema": JOURNAL_SCHEMA, "kind": "fill", "fill_id": fill_id, "order_id": order_id,
              "lifecycle_id": lifecycle_id, "symbol": symbol, "side": str(side), "qty": canonical_text(qty),
              "price": canonical_text(price), "gross": canonical_text(gross), "fee": canonical_text(fee),
              "bar_key": bar_key, "policy_fingerprint": policy_fingerprint}
    if (removed_cost is None) != (allocated_entry_fee is None) or (removed_cost is not None) != (str(side) == "SELL"):
        raise JournalMetaError("only a SELL carries removed_cost and allocated_entry_fee, and it needs both")
    if removed_cost is not None and allocated_entry_fee is not None:
        values["removed_cost"] = canonical_text(removed_cost)
        values["allocated_entry_fee"] = canonical_text(allocated_entry_fee)
    return _pairs(values)


def meta_fingerprint(meta: tuple[tuple[str, str], ...]) -> str:
    return sha256_hex({"v": 1, "meta": [list(p) for p in meta]})
