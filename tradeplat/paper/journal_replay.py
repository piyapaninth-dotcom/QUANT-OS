"""Independent replay of the structured journal (M5-G3-D-B). Pure: it reads only entries, a policy and a fee rate.

It never sees fills, orders or live positions. For each entry it takes side, quantity, posted price and lifecycle from
the evidence, recomputes gross, fee, removed cost, entry-fee share and realized P&L itself with the NumericPolicy, and
compares them with the evidence AND with the posted lines. Metadata is never trusted as the source of an amount.

Corruption rules: an entry whose evidence cannot be trusted is not applied and taints its symbol (or everything when the
symbol is unknown); a wrong posting is reported but the expected economics are applied for diagnosis only. Any problem
makes `verified` False and adds `replay_incomplete`: such a state is never an authoritative recovery. Duplicates are
detected by this replay's own id table (never the ledger's index) and are never applied twice. Problems are fixed codes
with an optional entry ordinal: no entry id, memo text, offered value or exception text is ever copied into them.
"""
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal, localcontext

from tradeplat.paper.exact_units import ExactArithmeticError, to_units
from tradeplat.paper.fills import Side
from tradeplat.paper.journal_meta import JOURNAL_SCHEMA, JournalMetaError, validate_meta
from tradeplat.paper.ledger import CAPITAL, CASH, FEES, REALIZED, Entry, Line, asset
from tradeplat.paper.numeric import NumericError, NumericPolicy

ZERO = Decimal(0)


@dataclass(frozen=True)
class SymbolState:
    symbol: str
    qty: Decimal
    cost: Decimal
    entry_fee_pool: Decimal
    lifecycle_id: str  # empty when flat


@dataclass(frozen=True)
class JournalState:
    verified: bool  # False whenever any problem exists: the numbers below are then diagnostic only
    cash: Decimal
    positions: tuple[SymbolState, ...]  # sorted by symbol
    allocated_entry_fees: Decimal
    realized_pnl: Decimal  # gross: posted proceeds minus removed cost; fees are separate
    total_fees: Decimal
    entries_checked: int
    tainted_symbols: tuple[str, ...]
    problems: tuple[str, ...]


@dataclass
class _Pos:
    qty: Decimal = ZERO
    cost: Decimal = ZERO
    pool: Decimal = ZERO
    life: str = ""


def _schema(e: Entry) -> str | None:
    return next((p[1] for p in e.meta if isinstance(p, tuple) and len(p) == 2 and p[0] == "schema"), None)


def _expected_lines(side: Side, symbol: str, gross: Decimal, fee: Decimal, removed: Decimal) -> dict[str, Decimal]:
    """Net debit-minus-credit per account for one fill, exactly the shape the exchange posts."""
    if side is Side.BUY:
        return {asset(symbol): gross, FEES: fee, CASH: -(gross + fee)}
    pnl = gross - removed
    out = {CASH: gross - fee, FEES: fee, asset(symbol): -removed, REALIZED: -pnl}
    return {k: v for k, v in out.items() if v}


def _amounts_valid(e: Entry) -> bool:
    """Every stored line is a Line of a named account with exact, representable, non-negative one-sided amounts. Checked
    before any arithmetic, so a malformed line is a finding even when another malformed line would cancel it."""
    for x in e.lines:
        if not isinstance(x, Line) or not isinstance(x.account, str):
            return False
        try:
            debit, credit = to_units(x.debit), to_units(x.credit)
        except ExactArithmeticError:
            return False
        if debit < 0 or credit < 0 or (debit and credit):
            return False
    return True


def replay_journal(entries: Sequence[Entry], policy: NumericPolicy, fee_rate: Decimal) -> JournalState:
    with localcontext() as ctx:
        ctx.prec = 80  # sums of 38-digit amounts must never round, whatever the caller's ambient context
        return _replay(entries, policy, fee_rate)


def _replay(entries: Sequence[Entry], policy: NumericPolicy, fee_rate: Decimal) -> JournalState:
    problems: list[str] = []
    positions: dict[str, _Pos] = {}
    tainted: set[str] = set()
    seen: dict[str, Entry] = {}
    cash = allocated = pnl_total = fees = ZERO
    have_deposit = False
    global_taint = False

    for i, e in enumerate(entries):
        def bad(code: str, symbol: str | None = None, i: int = i) -> None:
            nonlocal global_taint
            problems.append(f"{code}@{i}")
            if symbol is None:
                global_taint = True
            else:
                tainted.add(symbol)

        if e.entry_id in seen:
            bad("duplicate_entry_id" if seen[e.entry_id] == e else "conflicting_entry_id")
            continue
        seen[e.entry_id] = e
        if not e.meta:
            bad("missing_provenance")
            continue
        try:
            validate_meta(e.entry_id, e.meta)
        except JournalMetaError:
            bad("unknown_schema" if _schema(e) not in (None, JOURNAL_SCHEMA) else "meta_invalid")
            continue
        m = dict(e.meta)
        if m["policy_fingerprint"] != policy.fingerprint:
            bad("policy_mismatch", m.get("symbol"))
            continue
        if not _amounts_valid(e):
            bad("amount_invalid", m.get("symbol"))
            continue
        if sum((x.debit for x in e.lines), ZERO) != sum((x.credit for x in e.lines), ZERO):
            bad("unbalanced_entry", m.get("symbol"))
            continue
        actual: defaultdict[str, Decimal] = defaultdict(Decimal)
        for x in e.lines:
            actual[x.account] += x.debit - x.credit
        accounts = {x.account for x in e.lines}

        if m["kind"] == "deposit":
            amount = Decimal(m["amount"])
            if i != 0 or have_deposit:
                bad("deposit_misplaced")
                continue
            try:
                policy.check_initial_cash(amount)
            except NumericError:
                bad("numeric_invalid")
                continue
            have_deposit, cash = True, amount
            if accounts != {CASH, CAPITAL} or actual[CASH] != amount or actual[CAPITAL] != -amount:
                bad("deposit_lines_wrong")
            continue

        sym = m["symbol"]
        if not have_deposit:
            bad("entry_before_deposit", sym)
            continue
        if sym in tainted or global_taint:  # a corrupt earlier entry makes this symbol's later state unverifiable
            problems.append(f"tainted_input@{i}")
            tainted.add(sym)
            continue
        pos = positions.setdefault(sym, _Pos())
        side, qty, price = Side(m["side"]), Decimal(m["qty"]), Decimal(m["price"])
        try:
            gross = policy.gross(side, qty, price)
            fee = policy.fee(gross, fee_rate)
            if side is Side.BUY:
                life_ok = m["lifecycle_id"] == m["order_id"] if pos.qty == 0 else m["lifecycle_id"] == pos.life
                if not life_ok:
                    bad("lifecycle_wrong", sym)
                    continue
                removed, share = ZERO, ZERO
                new_qty = pos.qty + qty
                new_cost = policy.check_amount(pos.cost + gross, "position cost")
                new_pool = policy.check_amount(pos.pool + fee, "entry fee pool")
            else:
                if pos.qty == 0 or qty > pos.qty:
                    bad("oversell", sym)
                    continue
                if m["lifecycle_id"] != pos.life:
                    bad("lifecycle_wrong", sym)
                    continue
                removed = policy.removed_cost(pos.cost, qty, pos.qty)
                share, new_pool = policy.split_entry_fee(pos.pool, qty, pos.qty)
                new_qty, new_cost = pos.qty - qty, pos.cost - removed
        except NumericError:
            bad("numeric_invalid", sym)
            continue

        # compare what the evidence says, then what was posted, against the independent figures
        evidence = [("gross_wrong", Decimal(m["gross"]), gross), ("fee_wrong", Decimal(m["fee"]), fee)]
        if side is Side.SELL:
            evidence += [("cost_removed_wrong", Decimal(m["removed_cost"]), removed),
                         ("allocated_fee_wrong", Decimal(m["allocated_entry_fee"]), share)]
        wrong = [code for code, got, want in evidence if got != want]
        want_lines = _expected_lines(side, sym, gross, fee, removed)
        for account, code in ((CASH, "cash_wrong"), (FEES, "fee_line_wrong"), (asset(sym), "asset_line_wrong"),
                              (REALIZED, "pnl_wrong")):
            if account not in want_lines and account not in accounts:
                continue
            if account in want_lines and account not in accounts:
                wrong.append("line_missing")
            elif actual[account] != want_lines.get(account, ZERO):
                wrong.append(code)
        if accounts - set(want_lines) and not wrong:
            wrong.append("line_extra")
        elif len(e.lines) != len(want_lines) and not wrong:
            wrong.append("line_extra")  # the right accounts and sums but split or doubled lines
        for code in wrong:
            bad(code, sym)

        pos.qty, pos.cost, pos.pool = new_qty, new_cost, new_pool  # the independent figures, never the posted ones
        if side is Side.BUY:
            cash -= gross + fee
            if pos.life == "":
                pos.life = m["order_id"]
        else:
            cash += gross - fee
            allocated += share
            pnl_total += gross - removed
            if pos.qty == 0:
                pos.life = ""
        fees += fee

    if not have_deposit and not any(p.startswith(("missing_provenance", "meta_invalid", "unknown_schema"))
                                    for p in problems):
        problems.append("deposit_missing")
    for sym, p in positions.items():
        if p.qty == 0 and (p.cost != 0 or p.pool != 0):
            problems.append("flat_residue")
            tainted.add(sym)
    if problems:
        problems.append("replay_incomplete")
    return JournalState(
        verified=not problems, cash=cash,
        positions=tuple(SymbolState(s, p.qty, p.cost, p.pool, p.life) for s, p in sorted(positions.items())),
        allocated_entry_fees=allocated, realized_pnl=pnl_total, total_fees=fees, entries_checked=len(entries),
        tainted_symbols=tuple(sorted(tainted)), problems=tuple(problems))
