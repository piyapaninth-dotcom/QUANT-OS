"""Read-only portfolio numbers from a verified journal (M7 step 2a, D-030).

No second accounting engine: the journal is rebuilt, on a copy, by `rebuild_exchange`, which refuses anything that does
not reconcile. The copy takes the writer epoch, so the real journal is never touched. Money is exact decimal text;
ratios are rounded down to 6 places. Marks are the last processed bar closes, never live prices.
"""
from datetime import UTC, datetime, timedelta
from decimal import Context, Decimal, localcontext
from fractions import Fraction
from typing import Any

from tradeplat.core.config import RiskConfig
from tradeplat.paper.exchange import _dec, _fr  # the engine's own exact conversions
from tradeplat.paper.journal import InMemoryJournal
from tradeplat.paper.ledger import FEES
from tradeplat.paper.numeric import NumericPolicy
from tradeplat.paper.readmodel import UntrustedJournal, _trusted
from tradeplat.paper.rebuild import RebuildError, rebuild_exchange
from tradeplat.paper.recovery import head_fingerprint

VERSION = "portfolio-v1"


def _text(x: Decimal | Fraction) -> str:
    return format(_dec(x) if isinstance(x, Fraction) else x, "f")


def _ratio(part: Fraction, whole: Fraction) -> str | None:
    return _text(Fraction(part * 10**6 // whole, 10**6)) if whole > 0 else None


def portfolio_view(journal: InMemoryJournal, cfg: RiskConfig, policy: NumericPolicy, *, participation: Decimal,
                   allowed: frozenset[str], now: datetime) -> dict[str, Any]:
    """Raises UntrustedJournal for a journal that fails any check. Changes nothing, the high-water mark included."""
    if now.utcoffset() is None:
        raise ValueError("now must be timezone-aware")
    with localcontext(Context()):  # the caller's Decimal precision and traps must not change a number
        r = _trusted(journal, allowed)
        copy = InMemoryJournal(journal.genesis)
        copy.entries, copy.epoch = list(journal.entries), journal.epoch
        try:
            ex = rebuild_exchange(copy, cfg, policy, participation=participation, allowed=allowed)
        except RebuildError as e:
            raise UntrustedJournal(e.problems) from None
        seq, state = head_fingerprint(journal, r)

        held = {s: p for s, p in ex.positions.items() if p.qty > 0}
        max_age = timedelta(seconds=cfg.max_data_age_seconds["price"])
        positions: list[dict[str, Any]] = []
        for sym, p in sorted(held.items()):
            price, closed = r.marks.get(sym, (None, None))
            positions.append({
                "symbol": sym, "qty": _text(p.qty), "cost": _text(p.cost),
                "mark": None if price is None or closed is None else {
                    "price": _text(price), "bar_close_time": closed.isoformat(), "source": "last_processed_bar",
                    "fresh": timedelta(0) <= now - closed <= max_age},
                "value": None, "unrealized_pnl": None, "allocation": None})

        fees = ex.ledger.balance(FEES)
        net = ex.ledger.realized_net_since(datetime.min.replace(tzinfo=UTC))
        reserved, quantum = ex._reserved(), _fr(policy.quote_quantum)  # noqa: SLF001
        out: dict[str, Any] = {
            "cash": _text(ex.cash), "reserved_cash": _text(-(-reserved // quantum) * quantum),  # rounded up
            "fees_total": _text(fees), "realized_pnl_net": _text(net),
            "realized_pnl_gross": _text(_fr(net) + _fr(fees)),
            "halted": ex.halted, "integrity_blocked": ex.integrity_blocked, "positions": positions,
            "equity": None, "available_cash": None, "unrealized_pnl": None, "realized_pnl_today": None,
            "realized_pnl_week": None, "exposure": None, "concentration": None,
            "provenance": {"journal_seq": seq, "state_fingerprint": state, "risk_config_sha256": cfg.sha256,
                           "policy_fingerprint": policy.fingerprint, "calculation": VERSION, "as_of": now.isoformat()},
        }
        if any(x["mark"] is None for x in positions):  # never value a holding without a price
            out["valuation"] = "unavailable"
            return out

        snap = ex._valued({s: r.marks[s][0] for s in held}, now)[0]  # noqa: SLF001
        equity = _fr(snap.equity)
        by_symbol = {x.symbol: x for x in snap.positions}
        for row in positions:
            v = by_symbol[row["symbol"]]
            row["value"], row["unrealized_pnl"] = _text(v.notional), _text(v.unrealized_pnl)
            row["allocation"] = _ratio(_fr(v.notional), equity)
        values = [_fr(x.notional) for x in snap.positions]
        out.update(
            equity=_text(snap.equity), available_cash=_text(snap.available_cash),
            unrealized_pnl=_text(sum((_fr(x.unrealized_pnl) for x in snap.positions), Fraction(0))),
            realized_pnl_today=_text(snap.realized_pnl_today), realized_pnl_week=_text(snap.realized_pnl_week),
            exposure=_ratio(sum(values, Fraction(0)), equity),
            concentration=_ratio(max(values, default=Fraction(0)), equity),
            valuation="stale" if any(not x["mark"]["fresh"] for x in positions) else "current")
        return out
