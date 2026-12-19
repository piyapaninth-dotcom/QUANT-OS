"""Read-only views over a journal (M5-G4-C-J7): orders, trades and a reconciliation report.

Everything is derived from the committed evidence with `recovery.reconstruct`; nothing is written and no exchange is
needed. The initial cash is read from the genesis deposit, because the journal stores only the genesis hash.
A view of a journal whose chain does not verify is still returned, with the problems listed: it must not be trusted.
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


def orders_view(journal: InMemoryJournal, allowed: frozenset[str]) -> list[dict[str, Any]]:
    return [{"order_id": o.order_id, "symbol": o.symbol, "side": o.side, "kind": o.kind, "status": o.status,
             "parent_id": o.parent_id, "original_qty": _dec(o.original_qty), "filled_qty": _dec(o.filled_qty),
             "remaining_qty": _dec(o.remaining_qty), "terminal_reason": o.terminal_reason}
            for o in project(journal, allowed).orders.values()]


def trades_view(journal: InMemoryJournal) -> list[dict[str, Any]]:
    """Every fill in journal order, with its fee. Prices and fees are exact decimal strings, never floats."""
    out = []
    for en in journal.entries:
        for ev in en.unit.evidence:
            if ev.stream == "fill":
                _, fill_id, order_id, symbol, side, qty, price, fee, at = ev.record
                out.append({"seq": en.seq, "fill_id": fill_id, "order_id": order_id, "symbol": symbol, "side": side,
                            "qty": qty, "price": price, "fee": fee, "at": at})
    return out


def reconciliation(journal: InMemoryJournal, allowed: frozenset[str]) -> dict[str, Any]:
    r = project(journal, allowed)
    chain = [f"{code}@{seq}" for code, seq in journal.verify()]
    return {"journal_seq": len(journal.entries), "head_hash": journal.head_hash, "chain_problems": chain,
            "projection_problems": list(r.problems), "reconciled": not chain and not r.problems,
            "cash": str(r.cash), "halted": r.halted, "integrity_blocked": r.integrity_failure,
            "positions": {s: {"qty": str(q), "cost": str(c)} for s, (q, c) in r.positions.items() if q != 0},
            "fees_total": str(r.fees_from_fills)}
