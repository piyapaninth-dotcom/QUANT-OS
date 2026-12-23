"""Read-only views over a journal (M5-G4-C-J7): orders, trades and a reconciliation report.

Everything is derived from the committed evidence with `recovery.reconstruct`; nothing is written and no exchange is
needed. The initial cash is read from the genesis deposit, because the journal stores only the genesis hash.
Orders and trades refuse (UntrustedJournal) a journal with chain or projection problems; only the reconciliation
report still answers for one, because listing the problems is its job (D-029).
"""
from decimal import Decimal
from fractions import Fraction
from typing import Any

from tradeplat.paper.journal import GenesisIdentity, InMemoryJournal
from tradeplat.paper.recovery import Recovered, reconstruct


def _dec(x: Fraction) -> str:
    return str(Decimal(x.numerator) / Decimal(x.denominator))


def _initial_cash(journal: InMemoryJournal) -> Decimal:
    for en in journal.entries[:1]:
        for ev in en.unit.evidence:
            if ev.stream == "ledger_entry" and ev.ident == "deposit:initial":
                return Decimal(ev.record[4][0][1])  # first line: CASH debit
    return Decimal(0)


def project(journal: InMemoryJournal, allowed: frozenset[str]) -> Recovered:
    """`allowed` = the operator allow-list: a resume by anyone else is a problem, never honored."""
    g = GenesisIdentity("", "", _initial_cash(journal), "PAPER", Decimal(0))
    return reconstruct(journal, g, allowed)


class UntrustedJournal(ValueError):
    def __init__(self, problems: list[str]) -> None:
        super().__init__("the paper journal failed verification")
        self.problems = problems


def _checked(journal: InMemoryJournal, allowed: frozenset[str]) -> tuple[Recovered, list[str], list[str]]:
    """(projection, chain problems, projection problems). A record too malformed to read is refused, never a crash."""
    try:
        r = project(journal, allowed)
        return r, [f"{code}@{seq}" for code, seq in journal.verify()], list(r.problems)
    except (ValueError, KeyError, TypeError, IndexError, ArithmeticError):
        raise UntrustedJournal(["evidence:unreadable"]) from None


def _trusted(journal: InMemoryJournal, allowed: frozenset[str]) -> Recovered:
    r, chain, projection = _checked(journal, allowed)
    if chain or projection:
        raise UntrustedJournal(chain + projection)
    return r


def orders_view(journal: InMemoryJournal, allowed: frozenset[str]) -> list[dict[str, Any]]:
    return [{"order_id": o.order_id, "symbol": o.symbol, "side": o.side, "kind": o.kind, "status": o.status,
             "parent_id": o.parent_id, "original_qty": _dec(o.original_qty), "filled_qty": _dec(o.filled_qty),
             "remaining_qty": _dec(o.remaining_qty), "terminal_reason": o.terminal_reason}
            for o in _trusted(journal, allowed).orders.values()]


def trades_view(journal: InMemoryJournal, allowed: frozenset[str]) -> list[dict[str, Any]]:
    """Every fill in journal order, with its fee. Prices and fees are exact decimal strings, never floats."""
    _trusted(journal, allowed)
    out = []
    for en in journal.entries:
        for ev in en.unit.evidence:
            if ev.stream == "fill":
                _, fill_id, order_id, symbol, side, qty, price, fee, at = ev.record
                out.append({"seq": en.seq, "fill_id": fill_id, "order_id": order_id, "symbol": symbol, "side": side,
                            "qty": qty, "price": price, "fee": fee, "at": at})
    return out


def reconciliation(journal: InMemoryJournal, allowed: frozenset[str]) -> dict[str, Any]:
    r, chain, projection = _checked(journal, allowed)
    return {"journal_seq": len(journal.entries), "head_hash": journal.head_hash, "chain_problems": chain,
            "projection_problems": projection, "reconciled": not chain and not projection,
            "cash": str(r.cash), "halted": r.halted, "integrity_blocked": r.integrity_failure,
            "positions": {s: {"qty": str(q), "cost": str(c)} for s, (q, c) in r.positions.items() if q != 0},
            "fees_total": str(r.fees_from_fills)}
