"""Performance metrics from an equity curve and closed-trade P&L.

Money inputs are Decimal. Ratios (Sharpe etc.) are statistics, not accounting,
so they use float (computed from exact fractions, then rounded once to a float). Decimal results are exact
fractions rounded once, half-even, to 28 digits in a private context: the ambient context is never used.
Annualization: caller passes periods_per_year (e.g. 365 for
daily crypto bars); risk-free rate is 0. Sample (n-1) standard deviation.

Execution metrics (version 3, `add_execution`), all over the scored bars:
* gross_return: net_return plus actual fees and execution slippage (fill price against the price the same order had
  without slippage or tick rounding), as a share of starting equity. A static add-back: no resizing is re-simulated.
* average_exposure, max_exposure: position value at each bar close divided by equity at that close. Long only.
* turnover: bought plus sold notional (two-sided) divided by the average equity at bar closes. Not annualized.
* average_win, average_loss: mean NET P&L of completed winning / losing round trips; breakeven_trades counts the rest.
* average_holding_seconds: first entry fill to final exit fill, per completed round trip; fills carry bar close times.
* trades_per_year: completed round trips per scored calendar day, times 365.25.
* benchmark_return: all starting cash buys at the first scored bar's open with the same slippage and taker fee, held
  and valued at the last close, no exit cost (an open strategy position is valued the same way). No lot or tick
  rounding, volume cap or risk limit. excess_return is net_return minus it.
A value that has no denominator is None and listed in `undefined` with the reason.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, replace
from datetime import datetime
from decimal import ROUND_HALF_EVEN, Context, Decimal
from fractions import Fraction

from tradeplat.core.decimals import ensure_expandable

METRICS_VERSION = 3  # 2: calmar_overflow; 3: execution metrics. Bump when a definition changes a result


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
    gross_return: Decimal | None = None  # this and below: None until add_execution
    average_exposure: Decimal | None = None
    max_exposure: Decimal | None = None
    turnover: Decimal | None = None
    average_win: Decimal | None = None
    average_loss: Decimal | None = None  # negative
    breakeven_trades: int | None = None
    average_holding_seconds: Decimal | None = None
    trades_per_year: Decimal | None = None
    benchmark_return: Decimal | None = None
    excess_return: Decimal | None = None
    undefined: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class Execution:
    buy: bool
    qty: Decimal
    price: Decimal  # what was paid or received per unit
    reference: Decimal  # the same fill without slippage or tick rounding
    fee: Decimal
    at: datetime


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


def add_execution(base: Metrics, *, equity: list[Decimal], trade_pnl: list[Decimal], holding_seconds: list[int],
                  executions: list[Execution], closes: list[tuple[datetime, Decimal]], first_open: Decimal,
                  bar_seconds: int, fee_rate: Decimal, slippage_bps: Decimal) -> Metrics:
    """`equity`: the starting point, then one per scored bar, in step with `closes` (close time, close price)."""
    eq = [_exact(e) for e in equity]
    if not closes or any(e <= 0 for e in eq) or len(holding_seconds) != len(trade_pnl):
        raise ValueError("equity, closes and trades do not line up")  # zip below checks the lengths
    pnl = [_exact(p) for p in trade_pnl]
    wins, losses = [p for p in pnl if p > 0], [p for p in pnl if p < 0]
    costs, traded, held = Fraction(0), Fraction(0), Fraction(0)
    exposure: list[Fraction] = []
    pending = sorted(executions, key=lambda x: x.at)
    done = 0
    for (at, close), value in zip(closes, eq[1:], strict=True):
        while done < len(pending) and pending[done].at <= at:
            x = pending[done]
            qty, price, reference = _exact(x.qty), _exact(x.price), _exact(x.reference)
            costs += _exact(x.fee) + qty * (price - reference if x.buy else reference - price)
            traded += qty * price
            held += qty if x.buy else -qty
            done += 1
        exposure.append(held * _exact(close) / value)
    if done != len(pending):
        raise ValueError("an execution lies after the last scored bar")
    net = eq[-1] / eq[0] - 1
    entry = _exact(first_open) * (1 + _exact(slippage_bps) / 10_000) * (1 + _exact(fee_rate))
    benchmark = _exact(closes[-1][1]) / entry - 1
    days = Fraction(len(closes) * bar_seconds, 86_400)
    undefined = tuple((name, reason) for name, values, reason in (
        ("average_win", wins, "no_winning_trades"), ("average_loss", losses, "no_losing_trades"),
        ("average_holding_seconds", pnl, "no_completed_trades")) if not values)

    def mean(values: list[Fraction]) -> Decimal | None:
        return _dec(sum(values, Fraction(0)) / len(values)) if values else None

    return replace(
        base, gross_return=_dec(net + costs / eq[0]), average_exposure=mean(exposure), max_exposure=_dec(max(exposure)),
        turnover=_dec(traded / (sum(eq[1:], Fraction(0)) / len(closes))), average_win=mean(wins),
        average_loss=mean(losses), breakeven_trades=len(pnl) - len(wins) - len(losses),
        average_holding_seconds=mean([Fraction(h) for h in holding_seconds]),
        trades_per_year=_dec(len(pnl) / days * Fraction(1461, 4)), benchmark_return=_dec(benchmark),
        excess_return=_dec(net - benchmark), undefined=undefined)
