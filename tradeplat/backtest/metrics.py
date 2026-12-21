"""Performance metrics from an equity curve and closed-trade P&L.

Money inputs are Decimal. Ratios (Sharpe etc.) are statistics, not accounting,
so they use float (computed from exact fractions, then rounded once to a float). Decimal results are exact
fractions rounded once, half-even, to 28 digits in a private context: the ambient context is never used.
Annualization: caller passes periods_per_year (e.g. 365 for
daily crypto bars); risk-free rate is 0. Sample (n-1) standard deviation.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from decimal import ROUND_HALF_EVEN, Context, Decimal
from fractions import Fraction

from tradeplat.core.decimals import ensure_expandable

METRICS_VERSION = 2  # 2: calmar_overflow; bump when a definition changes a result


@dataclass(frozen=True)
class Metrics:
    net_return: Decimal
    max_drawdown: Decimal  # positive fraction, 0.2 = 20% peak-to-trough
    win_rate: Decimal | None
    profit_factor: Decimal | None  # None when there are no losses
    expectancy: Decimal | None
    sharpe: float | None
    sortino: float | None
    calmar: float | None  # None: no drawdown (undefined), or see calmar_overflow
    calmar_overflow: bool = False  # the annualized return is too large for a float


def _std(xs: list[float]) -> float:
    m = sum(xs) / len(xs)
    return math.sqrt(sum((x - m) ** 2 for x in xs) / (len(xs) - 1))


def _dec(f: Fraction) -> Decimal:
    """Exact value rounded once, half-even, to 28 significant digits in a private context: the caller's context is
    never read, trapped or flagged."""
    return Context(prec=28, rounding=ROUND_HALF_EVEN, traps=[]).divide(Decimal(f.numerator), Decimal(f.denominator))


def _exact(x: Decimal) -> Fraction:
    return Fraction(ensure_expandable(x))  # ValueError for NaN, infinity or an absurd exponent


def compute(equity: list[Decimal], trade_pnl: list[Decimal], periods_per_year: int) -> Metrics:
    eq = [_exact(e) for e in equity]
    pnl = [_exact(p) for p in trade_pnl]
    if len(eq) < 2 or any(e <= 0 for e in eq):
        raise ValueError("equity needs >= 2 positive points")
    net = eq[-1] / eq[0] - 1
    peak, mdd = eq[0], Fraction(0)
    for e in eq:
        peak = max(peak, e)
        mdd = max(mdd, (peak - e) / peak)
    rets = [float(b / a - 1) for a, b in zip(eq, eq[1:], strict=False)]  # float(Fraction) is exactly rounded
    mean = sum(rets) / len(rets)
    sd = _std(rets) if len(rets) > 1 else 0.0
    down = [min(r, 0.0) for r in rets]
    dd = math.sqrt(sum(d * d for d in down) / len(down))
    k = math.sqrt(periods_per_year)
    wins = [p for p in pnl if p > 0]
    loss = -sum((p for p in pnl if p < 0), Fraction(0))
    years = len(rets) / periods_per_year
    try:
        cagr: float | None = float(eq[-1] / eq[0]) ** (1 / years) - 1
    except OverflowError:  # a short period annualized beyond a float: no Calmar, never a made-up number
        cagr = None
    calmar = cagr / float(mdd) if mdd and cagr is not None else None
    if calmar is not None and not math.isfinite(calmar):  # huge return over a tiny drawdown
        cagr = calmar = None
    return Metrics(
        net_return=_dec(net),
        max_drawdown=_dec(mdd),
        win_rate=_dec(Fraction(len(wins), len(pnl))) if pnl else None,
        profit_factor=_dec(sum(wins, Fraction(0)) / loss) if loss else None,
        expectancy=_dec(sum(pnl, Fraction(0)) / len(pnl)) if pnl else None,
        sharpe=mean / sd * k if sd else None,
        sortino=mean / dd * k if dd else None,
        calmar=calmar,
        calmar_overflow=bool(mdd) and cagr is None,
    )
