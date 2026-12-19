# ruff: noqa: E501  (the policy summary below is a table)
"""Independent exact reference for the M4/M5 risk and accounting contracts (M5-G4-B-D4-B1).

Imports only `fractions` and `math`: nothing from tradeplat, so no production arithmetic helper can leak in. Every
function takes Fractions (or ints) and returns Fractions, ints, bools or the fixed violation codes. The formulas are
written from the policy, in a different algebraic form from production where one exists (real division instead of
cross-multiplication, factored fee terms), and are checked against hand-computed vectors before production is compared.

Policy summary (rounding directions are part of the contract):
  budget = equity * pct / 100.                      loss per unit = |entry - stop| + (entry + stop) * fee + entry * slip / 10^4.
  max quantity = whole steps with qty * loss per unit <= budget (round DOWN).   cash required = qty * entry * (1 + fee + slip/10^4).
  spread too wide  <=>  (ask - bid) / ((ask + bid) / 2) * 10^4 > limit          (strict).
  exposure limits are strict (>); loss and drawdown limits are inclusive (>=); concurrent positions refuse at >= max.
  fill price = raw * (1 +- slip/10^4), ticks: buy UP, sell DOWN. gross: buy UP, sell DOWN to the quote quantum. fee: UP.
  entry fee pool: the part that stays = min(pool, pool * (held - exited) / held rounded UP); a full exit takes the pool.
  removed cost: min(cost, cost * sold / held rounded UP); a full exit takes the cost.
  free cash = max(cash - held reservations, 0) rounded DOWN to the quantum.  reservation share = reserved * remaining / qty."""
from fractions import Fraction
from math import ceil, floor

F = Fraction
BPS = F(10_000)


def up(x: Fraction, unit: Fraction) -> Fraction:
    return ceil(x / unit) * unit


def down(x: Fraction, unit: Fraction) -> Fraction:
    return floor(x / unit) * unit


def risk_budget(equity: Fraction, pct: Fraction) -> Fraction:
    return equity * pct / 100


def loss_per_unit(entry: Fraction, stop: Fraction, fee: Fraction, slip_bps: Fraction) -> Fraction:
    return abs(entry - stop) + (entry + stop) * fee + entry * slip_bps / BPS


def max_quantity(budget: Fraction, entry: Fraction, stop: Fraction, fee: Fraction, slip_bps: Fraction,
                 step: Fraction) -> Fraction | None:
    """None when the loss per unit is not positive (the production refusal)."""
    lpu = loss_per_unit(entry, stop, fee, slip_bps)
    return None if lpu <= 0 else floor(budget / lpu / step) * step


def cash_required(qty: Fraction, entry: Fraction, fee: Fraction, slip_bps: Fraction) -> Fraction:
    return qty * entry * (1 + fee + slip_bps / BPS)


def spread_too_wide(bid: Fraction, ask: Fraction, limit_bps: Fraction) -> bool:
    return (ask - bid) / ((ask + bid) / 2) * BPS > limit_bps


def insufficient_cash(required: Fraction, available: Fraction) -> bool:
    return required > available


def exposure_codes(symbol: str, new: Fraction, equity: Fraction, held: list[tuple[str, Fraction]], *,
                   position_pct: Fraction, total_pct: Fraction, symbol_pct: Fraction, correlated_pct: Fraction,
                   max_positions: int, groups: list[set[str]]) -> list[str]:
    def pct(x: Fraction) -> Fraction:
        return x / equity * 100

    out = []
    if pct(new) > position_pct:
        out.append("position_notional_too_large")
    if pct(sum((n for _, n in held), F(0)) + new) > total_pct:
        out.append("total_exposure_too_large")
    if len(held) >= max_positions:
        out.append("max_concurrent_positions")
    if pct(sum((n for s, n in held if s == symbol), F(0)) + new) > symbol_pct:
        out.append("symbol_concentration_too_high")
    for g in groups:
        if symbol in g and pct(sum((n for s, n in held if s in g), F(0)) + new) > correlated_pct:
            out.append("correlated_exposure_too_high")
    return out


def loss_codes(equity: Fraction, peak: Fraction, realized_today: Fraction, realized_week: Fraction,
               unrealized: Fraction, *, daily_pct: Fraction, weekly_pct: Fraction, drawdown_pct: Fraction) -> list[str]:
    out = []
    if -(realized_today + unrealized) / equity * 100 >= daily_pct:
        out.append("daily_loss_limit_reached")
    if -(realized_week + unrealized) / equity * 100 >= weekly_pct:
        out.append("weekly_loss_limit_reached")
    if (peak - equity) / peak * 100 >= drawdown_pct:
        out.append("max_drawdown_reached")
    return out


def reservation(reserved: Fraction, remaining: Fraction, qty: Fraction) -> Fraction:
    return reserved * remaining / qty


def free_cash(cash: Fraction, held: Fraction, quantum: Fraction) -> Fraction:
    return down(max(cash - held, F(0)), quantum)


def stop_risk_exceeds(cost: Fraction, entry_fees: Fraction, qty: Fraction, stop: Fraction, fee: Fraction,
                      budget: Fraction) -> bool:
    """Loss if everything held were sold at the stop paying the taker fee, against the budget (strict)."""
    return (cost + entry_fees) - qty * stop * (1 - fee) > budget


def fill_price(side: str, raw: Fraction, slip_bps: Fraction, tick: Fraction, slips: bool = True) -> Fraction:
    f = raw
    if slips:
        f = raw * (1 + slip_bps / BPS) if side == "BUY" else raw * (1 - slip_bps / BPS)
    return up(f, tick) if side == "BUY" else down(f, tick)


def gross(side: str, qty: Fraction, price: Fraction, quantum: Fraction) -> Fraction:
    return up(qty * price, quantum) if side == "BUY" else down(qty * price, quantum)


def fee(gross_: Fraction, rate: Fraction, quantum: Fraction) -> Fraction:
    return up(gross_ * rate, quantum)


def split_entry_fee(pool: Fraction, exited: Fraction, before: Fraction, quantum: Fraction) -> tuple[Fraction, Fraction]:
    """(share for the exited quantity, share that stays)."""
    if exited == before:
        return pool, F(0)
    stays = min(pool, up(pool * (before - exited) / before, quantum))
    return pool - stays, stays


def removed_cost(cost: Fraction, sold: Fraction, held: Fraction, quantum: Fraction) -> Fraction:
    return cost if sold == held else min(cost, up(cost * sold / held, quantum))


def gross_realized_pnl(sell_gross: Fraction, removed: Fraction) -> Fraction:
    """The REALIZED_PNL ledger figure: fees are NOT in it (they post to FEES)."""
    return sell_gross - removed


def lifecycle_net_loss(entries: list[tuple[Fraction, Fraction]], exits: list[tuple[Fraction, Fraction]]) -> Fraction:
    """Cash paid on entries (gross + fee) minus cash received on exits (gross - fee): the stop-gap convention."""
    return sum((g + f for g, f in entries), F(0)) - sum((g - f for g, f in exits), F(0))
