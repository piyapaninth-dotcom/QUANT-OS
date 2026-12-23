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
from tradeplat.core.schemas import PortfolioSnapshot
from tradeplat.paper.exchange import PaperExchange, _dec, _fr  # the engine's own exact conversions
from tradeplat.paper.journal import InMemoryJournal
from tradeplat.paper.ledger import FEES
from tradeplat.paper.numeric import NumericPolicy
from tradeplat.paper.readmodel import UntrustedJournal, _trusted
from tradeplat.paper.rebuild import RebuildError, rebuild_exchange
from tradeplat.paper.recovery import head_fingerprint
from tradeplat.trading.rules import loss_limit_violations

VERSION = "portfolio-v1"


def _text(x: Decimal | Fraction) -> str:
    return format(_dec(x) if isinstance(x, Fraction) else x, "f")


def _ratio(part: Fraction, whole: Fraction) -> str | None:
    return _text(Fraction(part * 10**6 // whole, 10**6)) if whole > 0 else None


def portfolio_view(journal: InMemoryJournal, cfg: RiskConfig, policy: NumericPolicy, *, participation: Decimal,
                   allowed: frozenset[str], now: datetime) -> dict[str, Any]:
    return _project(journal, cfg, policy, participation=participation, allowed=allowed, now=now)[0]


def _project(journal: InMemoryJournal, cfg: RiskConfig, policy: NumericPolicy, *, participation: Decimal,
             allowed: frozenset[str], now: datetime) -> tuple[dict[str, Any], PaperExchange, PortfolioSnapshot | None]:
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
            return out, ex, None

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
        return out, ex, snap


def risk_view(journal: InMemoryJournal, cfg: RiskConfig, policy: NumericPolicy, *, participation: Decimal,
              allowed: frozenset[str], now: datetime) -> dict[str, Any]:
    """How much of each limit is used. "reached" is decided by the risk engine's own rules on exact values; the shown
    percentages are rounded down. Exposure limits are judged on what is held now (`>`, as at submission)."""
    with localcontext(Context()):
        p, ex, snap = _project(journal, cfg, policy, participation=participation, allowed=allowed, now=now)
        out: dict[str, Any] = {
            "halted": p["halted"], "integrity_blocked": p["integrity_blocked"], "valuation": p["valuation"],
            "provenance": p["provenance"], "limits": None, "loss_limits_reached": None, "drawdown_pct": None,
            "events": [{"kind": e.kind.value, "at": e.at.isoformat(), "subject": e.trade_id,
                        "violations": list(e.violations)} for e in ex.risk_events],
        }
        if snap is None:
            return out
        equity, peak = _fr(snap.equity), _fr(snap.peak_equity)
        values = {x.symbol: _fr(x.notional) for x in snap.positions}
        unrealized = sum((_fr(x.unrealized_pnl) for x in snap.positions), Fraction(0))

        def row(used: Fraction, base: Fraction, limit: Decimal, over: bool) -> dict[str, Any]:
            return {"used_pct": _ratio(used * 100, base), "limit_pct": _text(limit), "reached": over}

        def held_row(used: Fraction, limit: Decimal) -> dict[str, Any]:
            return row(used, equity, limit, used * 100 > _fr(limit) * equity)

        reached = loss_limit_violations(snap, cfg)
        groups = [sum((v for s, v in values.items() if s in g), Fraction(0)) for g in cfg.correlation_groups]
        out["drawdown_pct"] = _ratio((peak - equity) * 100, peak)
        out["loss_limits_reached"] = reached
        out["limits"] = {
            "daily_loss": row(max(-(_fr(snap.realized_pnl_today) + unrealized), Fraction(0)), equity,
                              cfg.max_daily_loss_pct, "daily_loss_limit_reached" in reached),
            "weekly_loss": row(max(-(_fr(snap.realized_pnl_week) + unrealized), Fraction(0)), equity,
                               cfg.max_weekly_loss_pct, "weekly_loss_limit_reached" in reached),
            "drawdown": row(peak - equity, peak, cfg.max_drawdown_pct, "max_drawdown_reached" in reached),
            "total_exposure": held_row(sum(values.values(), Fraction(0)), cfg.max_total_exposure_pct),
            "symbol_concentration": held_row(max(values.values(), default=Fraction(0)),
                                             cfg.max_symbol_concentration_pct),
            "correlated_exposure": held_row(max(groups, default=Fraction(0)), cfg.max_correlated_exposure_pct),
            "positions": {"used": len(values), "limit": cfg.max_concurrent_positions,
                          "reached": len(values) >= cfg.max_concurrent_positions},
        }
        return out
