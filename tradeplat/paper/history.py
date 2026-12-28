"""Drawdown history and price correlation (D-047). Read-only and display only: no risk limit reads these.

Nothing is stored. Cash and holdings come from the verified journal's ledger and fills, prices from the closed candles.
A missing price makes a point unknown; it is never filled in.
"""
from datetime import UTC, datetime
from decimal import Decimal
from fractions import Fraction
from itertools import combinations
from statistics import StatisticsError, correlation
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from tradeplat.core.config import RiskConfig
from tradeplat.core.timeframes import Timeframe
from tradeplat.db import CandleRow
from tradeplat.market_data.models import Exchange
from tradeplat.paper.fills import Side
from tradeplat.paper.journal import InMemoryJournal
from tradeplat.paper.ledger import CASH
from tradeplat.paper.numeric import NumericPolicy
from tradeplat.paper.portfolio import _project, _ratio, _text
from tradeplat.strategies.canonical import sha256_hex

WINDOW_DAYS, MIN_RETURNS = 30, 20


def _ms(t: datetime) -> int:
    return int(t.timestamp() * 1000)


def _closes(s: Session, symbols: list[str], tf: Timeframe, start_ms: int, now: datetime
            ) -> tuple[dict[str, dict[int, Decimal]], str]:
    """symbol -> close time (ms) -> close price of the candles closed by `now`, and a fingerprint of those rows.
    One SELECT, so a correction committed meanwhile cannot show up for one symbol and not another."""
    rows = s.execute(select(CandleRow.symbol, CandleRow.open_time_ms, CandleRow.close).where(
        CandleRow.exchange == Exchange.BINANCE.value, CandleRow.symbol.in_(symbols), CandleRow.timeframe == tf.value,
        CandleRow.open_time_ms >= start_ms, CandleRow.open_time_ms <= _ms(now) - tf.duration_ms
    ).order_by(CandleRow.symbol, CandleRow.open_time_ms)).all()
    closes: dict[str, dict[int, Decimal]] = {sym: {} for sym in symbols}
    for sym, opened, close in rows:
        closes[sym][opened + tf.duration_ms] = close
    return closes, sha256_hex([tf.value, [[sym, opened, str(close)] for sym, opened, close in rows]])


def drawdown_view(journal: InMemoryJournal, s: Session, cfg: RiskConfig, policy: NumericPolicy, *,
                  participation: Decimal, allowed: frozenset[str], now: datetime, timeframe: Timeframe
                  ) -> dict[str, Any]:
    """Account value at each candle close since the deposit, and how far it is below the highest value before it.
    Only 1h and 1d: both grids start at the epoch.
    shortcut: every point is recomputed and returned on each call, page it once an account is many months old."""
    view, ex, _ = _project(journal, cfg, policy, participation=participation, allowed=allowed, now=now)
    deposit = ex.ledger.entries[0].at
    cash_moves = sorted((_ms(e.at), Fraction(x.debit) - Fraction(x.credit))
                        for e in ex.ledger.entries for x in e.lines if x.account == CASH)
    fills = sorted((_ms(f.at), f.symbol, Fraction(f.qty) if f.side is Side.BUY else -Fraction(f.qty))
                   for f in ex.fills)
    step = timeframe.duration_ms
    closes, used = _closes(s, sorted({f.symbol for f in ex.fills}), timeframe, _ms(deposit) - step, now)
    last = max((t for c in closes.values() for t in c), default=0)

    points: list[dict[str, Any]] = []
    cash, qty, i, j = Fraction(0), dict.fromkeys(closes, Fraction(0)), 0, 0
    peak, worst, unknown = Fraction(ex.initial_cash), Fraction(0), 0
    for t in range(-(-_ms(deposit) // step) * step, last + 1, step):
        while i < len(cash_moves) and cash_moves[i][0] <= t:
            cash, i = cash + cash_moves[i][1], i + 1
        while j < len(fills) and fills[j][0] <= t:
            qty[fills[j][1]], j = qty[fills[j][1]] + fills[j][2], j + 1
        held = {sym: q for sym, q in qty.items() if q > 0}
        at = datetime.fromtimestamp(t / 1000, UTC).isoformat()
        missing = sorted(sym for sym in held if t not in closes[sym])
        if missing:
            unknown += 1
            points.append({"at": at, "equity": None, "drawdown_pct": None, "missing_prices": missing})
            continue
        equity = cash + sum((q * Fraction(closes[sym][t]) for sym, q in held.items()), Fraction(0))
        peak = max(peak, equity)
        down = (peak - equity) / peak
        worst = max(worst, down)
        points.append({"at": at, "equity": _text(equity), "drawdown_pct": _ratio(down * 100, Fraction(1)),
                       "missing_prices": []})
    known = len(points) > unknown  # with no valued point the maximum is unknown, never zero
    return {"timeframe": timeframe.value, "points": points, "peak_equity": _text(peak) if known else None,
            "max_drawdown_pct": _ratio(worst * 100, Fraction(1)) if known else None,
            "max_drawdown_is_lower_bound": unknown > 0, "unknown_points": unknown,
            "provenance": {**view["provenance"], "calculation": "drawdown-v1", "candles_sha256": used}}


def correlation_view(s: Session, *, now: datetime) -> dict[str, Any]:
    """Pearson correlation of daily returns over the last WINDOW_DAYS stored days, for every pair of stored symbols.
    A return needs both that day and the day before. Statistics, not money, so floats are used."""
    day = Timeframe.D1.duration_ms
    daily = (CandleRow.exchange == Exchange.BINANCE.value, CandleRow.timeframe == Timeframe.D1.value)
    symbols = sorted(s.scalars(select(CandleRow.symbol).where(*daily).distinct()))
    newest = s.scalar(select(CandleRow.open_time_ms).where(*daily, CandleRow.open_time_ms <= _ms(now) - day)
                      .order_by(CandleRow.open_time_ms.desc()).limit(1))
    all_closes, used = _closes(s, symbols, Timeframe.D1, (newest or 0) - WINDOW_DAYS * day, now)
    returns = {sym: {t: float(c / closes[t - day]) - 1 for t, c in closes.items() if t - day in closes}
               for sym, closes in all_closes.items()}
    pairs: list[dict[str, Any]] = []
    for a, b in combinations(symbols, 2):
        shared = sorted(returns[a].keys() & returns[b].keys())
        value: float | None = None
        reason: str | None = "not_enough_data"
        if len(shared) >= MIN_RETURNS:
            try:
                value = round(correlation([returns[a][t] for t in shared], [returns[b][t] for t in shared]), 4)
                reason = None
            except StatisticsError:
                reason = "no_price_change"
        pairs.append({"symbols": [a, b], "correlation": value, "shared_days": len(shared), "reason": reason})
    return {"window_days": WINDOW_DAYS, "min_shared_days": MIN_RETURNS,
            "newest_day": None if newest is None else datetime.fromtimestamp(newest / 1000, UTC).date().isoformat(),
            "symbols": symbols, "pairs": pairs, "calculation": "correlation-v1",
            "candles_sha256": used, "as_of": now.isoformat()}
