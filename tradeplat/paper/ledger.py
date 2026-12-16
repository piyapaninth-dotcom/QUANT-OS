"""Double-entry ledger in Decimal. Entries are immutable; balances are derived, never stored (M5)."""
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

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


class Ledger:
    def __init__(self) -> None:
        self.entries: list[Entry] = []
        self._by_id: dict[str, Entry] = {}

    def post(self, e: Entry) -> bool:
        """Append a balanced entry. Returns False for an exact replay; raises if the id is reused with other content.
        Malformed journal evidence is refused first (JournalMetaError), before the id is even looked up."""
        if e.meta:
            validate_meta(e.entry_id, e.meta)
        old = self._by_id.get(e.entry_id)
        if old is not None:
            if old != e:
                raise LedgerError(f"entry id {e.entry_id!r} reused with different content")
            return False
        if any(x.debit < 0 or x.credit < 0 or (x.debit and x.credit) for x in e.lines):
            raise LedgerError("a line needs one non-negative side")
        total = sum((x.debit for x in e.lines), Decimal(0))
        if total <= 0 or total != sum((x.credit for x in e.lines), Decimal(0)):
            raise LedgerError("entry does not balance")
        self.entries.append(e)
        self._by_id[e.entry_id] = e
        return True

    def balance(self, account: str) -> Decimal:
        """Debits minus credits. Positive for CASH/ASSET/FEES, negative for CAPITAL/REALIZED_PNL profit."""
        return sum((x.debit - x.credit for e in self.entries for x in e.lines if x.account == account), Decimal(0))

    def realized_net_since(self, since: datetime) -> Decimal:
        """Realized P&L minus fees for entries at or after `since` (what the daily/weekly loss limits count)."""
        total = Decimal(0)
        for e in self.entries:
            if e.at >= since:
                for x in e.lines:
                    if x.account == REALIZED:
                        total += x.credit - x.debit
                    elif x.account == FEES:
                        total -= x.debit - x.credit
        return total

    def is_balanced(self) -> bool:
        return sum((x.debit - x.credit for e in self.entries for x in e.lines), Decimal(0)) == 0
