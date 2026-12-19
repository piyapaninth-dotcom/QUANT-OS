"""Performance metrics from an equity curve and closed-trade P&L.

Money inputs are Decimal. Ratios (Sharpe etc.) are statistics, not accounting,
so they use float. Annualization: caller passes periods_per_year (e.g. 365 for
daily crypto bars); risk-free rate is 0. Sample (n-1) standard deviation.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from decimal import Decimal


@dataclass(frozen=True)
class Metrics:
    net_return: Decimal
    max_drawdown: Decimal  # positive fraction, 0.2 = 20% peak-to-trough
    win_rate: Decimal | None
    profit_factor: Decimal | None  # None when there are no losses
    expectancy: Decimal | None
    sharpe: float | None
    sortino: float | None
    calmar: float | None


def _std(xs: list[float]) -> float:
    m = sum(xs) / len(xs)
    return math.sqrt(sum((x - m) ** 2 for x in xs) / (len(xs) - 1))


def compute(equity: list[Decimal], trade_pnl: list[Decimal], periods_per_year: int) -> Metrics:
    if len(equity) < 2 or any(e <= 0 for e in equity):
        raise ValueError("equity needs >= 2 positive points")
    net = equity[-1] / equity[0] - 1
    peak, mdd = equity[0], Decimal(0)
    for e in equity:
        peak = max(peak, e)
        mdd = max(mdd, (peak - e) / peak)
    rets = [float(b / a - 1) for a, b in zip(equity, equity[1:], strict=False)]
    mean = sum(rets) / len(rets)
    sd = _std(rets) if len(rets) > 1 else 0.0
    down = [min(r, 0.0) for r in rets]
    dd = math.sqrt(sum(d * d for d in down) / len(down))
    k = math.sqrt(periods_per_year)
    wins = [p for p in trade_pnl if p > 0]
    loss = -sum((p for p in trade_pnl if p < 0), Decimal(0))
    years = len(rets) / periods_per_year
    cagr = float(equity[-1] / equity[0]) ** (1 / years) - 1
    return Metrics(
        net_return=net,
        max_drawdown=mdd,
        win_rate=Decimal(len(wins)) / len(trade_pnl) if trade_pnl else None,
        profit_factor=sum(wins, Decimal(0)) / loss if loss else None,
        expectancy=sum(trade_pnl, Decimal(0)) / len(trade_pnl) if trade_pnl else None,
        sharpe=mean / sd * k if sd else None,
        sortino=mean / dd * k if dd else None,
        calmar=cagr / float(mdd) if mdd else None,
    )
