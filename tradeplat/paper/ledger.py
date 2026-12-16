"""Double-entry ledger in Decimal. Entries are immutable; balances are derived, never stored (M5).

All sums are exact integers of 10^-18 units (the NUMERIC(38,18) scale), built from the Decimal digit tuple: no Decimal
context is read, so ambient precision and rounding mode cannot change a balance, and nothing is ever rounded."""
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from tradeplat.core.decimals import fits_exact_decimal
from tradeplat.paper.journal_meta import validate_meta

CASH = "CASH"
CAPITAL = "CAPITAL"
FEES = "FEES"
REALIZED = "REALIZED_PNL"


def asset(symbol: str) -> str:
    return f"ASSET:{symbol}"


@dataclass(frozen=True)
class Line:
    account: str
    debit: Decimal = Decimal(0)
    credit: Decimal = Decimal(0)


@dataclass(frozen=True)
class Entry:
    entry_id: str  # idempotency key: one economic event is applied once
    at: datetime
    memo: str
    lines: tuple[Line, ...]
    meta: tuple[tuple[str, str], ...] = ()  # structured journal evidence (journal_meta.py); () = legacy entry


class LedgerError(ValueError):
    pass


SCALE = 18  # fractional digits of NUMERIC(38,18)


def _units(x: object) -> int:
    """A posted amount as an exact integer count of 10^-18. Fixed-text error: nothing offered is echoed."""
    if type(x) is not Decimal or not x.is_finite() or not fits_exact_decimal(x):
        raise LedgerError("invalid amount")
    sign, digits, exponent = x.as_tuple()
    n: int = int("".join(map(str, digits)))  # an integer: exact, no context
    shift = int(exponent) + SCALE
    if shift >= 0:
        n *= 10 ** shift
    else:  # fits_exact_decimal guarantees the dropped digits are zeros
        n, rest = divmod(n, 10 ** -shift)
        if rest:
            raise LedgerError("invalid amount")
    return int(-n if sign else n)


def _decimal(units: int) -> Decimal:
    """Exact Decimal of an integer count of 10^-18 (digit tuple: no context, no rounding; trailing zeros trimmed)."""
    exponent = -SCALE
    n = abs(units)
    while exponent < 0 and n % 10 == 0:
        n //= 10
        exponent += 1
    return Decimal((1 if units < 0 else 0, tuple(int(c) for c in str(n)), exponent))


class Ledger:
    def __init__(self) -> None:
        self.entries: list[Entry] = []
        self._by_id: dict[str, Entry] = {}

    def post(self, e: Entry) -> bool:
        """Append a balanced entry. Returns False for an exact replay; raises if the id is reused with other content.
        Everything is validated before anything is stored: amounts, sides, balance, journal evidence, then the id."""
        debit = credit = 0
        for x in e.lines:
            d, c = _units(x.debit), _units(x.credit)
            if d < 0 or c < 0 or (d and c):
                raise LedgerError("a line needs one non-negative side")
            debit, credit = debit + d, credit + c
        if debit <= 0 or debit != credit:
            raise LedgerError("entry does not balance")
        if e.meta:
            validate_meta(e.entry_id, e.meta)
        old = self._by_id.get(e.entry_id)
        if old is not None:
            if old != e:
                raise LedgerError("entry id reused with different content")
            return False
        self.entries.append(e)
        self._by_id[e.entry_id] = e
        return True

    def balance(self, account: str) -> Decimal:
        """Debits minus credits. Positive for CASH/ASSET/FEES, negative for CAPITAL/REALIZED_PNL profit."""
        return _decimal(sum((_units(x.debit) - _units(x.credit)
                             for e in self.entries for x in e.lines if x.account == account), 0))

    def realized_net_since(self, since: datetime) -> Decimal:
        """Realized P&L minus fees for entries at or after `since` (what the daily/weekly loss limits count)."""
        total = 0
        for e in self.entries:
            if e.at >= since:
                for x in e.lines:
                    if x.account == REALIZED:
                        total += _units(x.credit) - _units(x.debit)
                    elif x.account == FEES:
                        total -= _units(x.debit) - _units(x.credit)
        return _decimal(total)

    def is_balanced(self) -> bool:
        return sum((_units(x.debit) - _units(x.credit) for e in self.entries for x in e.lines), 0) == 0
