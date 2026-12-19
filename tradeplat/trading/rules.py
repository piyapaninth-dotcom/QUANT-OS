"""Pure portfolio risk rules shared by the M4 submission check (`evaluate`) and the M5 fill-time check.
No I/O, no state: the same inputs always give the same violation codes, in a fixed order.

Every comparison is made in exact Fractions (M5-G4-B-D1), so no decision depends on the ambient Decimal context
(precision, rounding mode, traps). Percentage tests are cross-multiplied, so no rule divides. Public inputs are Decimals
and outputs are unchanged; a non-finite or non-Decimal operand, or a non-positive equity or peak, is refused with fixed
text that never echoes the offered value. A caller that rounds a figure BEFORE passing it in keeps that rounding."""
from decimal import Decimal
from fractions import Fraction

from tradeplat.core.config import RiskConfig
from tradeplat.core.decimals import ensure_expandable
from tradeplat.core.schemas import PortfolioSnapshot

HUNDRED = Decimal(100)
_100 = Fraction(100)
MAX_FRACTION_DIGITS = 40  # the same finite-form limit as numeric.to_decimal


def _q(x: object) -> Fraction:
    """A Decimal operand as an exact Fraction; anything else (floats, NaN, Infinity, ints) is refused."""
    return Fraction(ensure_expandable(x))  # refuses non-Decimal, non-finite and huge-exponent operands first


def _positive(x: object) -> Fraction:
    f = _q(x)
    if f <= 0:
        raise ValueError("operand must be positive")
    return f


def _exact_decimal(f: Fraction) -> Decimal:
    """The exact Decimal for a Fraction with a finite decimal form, never rounded; refuses otherwise."""
    k = 0
    while (10**k) % f.denominator:
        k += 1
        if k > MAX_FRACTION_DIGITS:
            raise ValueError("value has no finite decimal form")
    n = f.numerator * (10**k // f.denominator)
    return Decimal((int(n < 0), tuple(int(c) for c in str(abs(n))), -k))


def risk_budget_exact(equity: Decimal, cfg: RiskConfig) -> Fraction:
    """The most one trade may lose: `max_risk_per_trade_pct` of the equity it is judged against, exactly."""
    return _q(equity) * _q(cfg.max_risk_per_trade_pct) / _100


def risk_budget(equity: Decimal, cfg: RiskConfig) -> Decimal:
    """The exact budget as a Decimal (evidence). Never rounded; comparisons use risk_budget_exact."""
    return _exact_decimal(risk_budget_exact(equity, cfg))


def cash_violations(cash_required: Decimal, available_cash: Decimal) -> list[str]:
    return ["insufficient_cash"] if _q(cash_required) > _q(available_cash) else []


def exposure_violations(symbol: str, notional: Decimal, pf: PortfolioSnapshot, cfg: RiskConfig) -> list[str]:
    """Exposure the portfolio would have after adding `notional` of `symbol`."""
    v: list[str] = []
    eq = _positive(pf.equity)
    new = _q(notional)
    held = [(x.symbol, _q(x.notional)) for x in pf.positions]

    def over(x: Fraction, limit: Decimal) -> bool:
        return x * _100 > _q(limit) * eq  # x / equity * 100 > limit, equity being positive

    existing = sum((n for _, n in held), Fraction(0))
    if over(new, cfg.max_position_notional_pct):
        v.append("position_notional_too_large")
    if over(existing + new, cfg.max_total_exposure_pct):
        v.append("total_exposure_too_large")
    if len(pf.positions) >= cfg.max_concurrent_positions:
        v.append("max_concurrent_positions")
    if over(sum((n for s, n in held if s == symbol), Fraction(0)) + new, cfg.max_symbol_concentration_pct):
        v.append("symbol_concentration_too_high")
    for group in cfg.correlation_groups:
        if symbol in group:
            if over(sum((n for s, n in held if s in group), Fraction(0)) + new, cfg.max_correlated_exposure_pct):
                v.append("correlated_exposure_too_high")
    return v


def loss_limit_violations(pf: PortfolioSnapshot, cfg: RiskConfig) -> list[str]:
    """Daily and weekly loss (unrealized counts) and drawdown from peak equity."""
    v: list[str] = []
    eq, peak = _positive(pf.equity), _positive(pf.peak_equity)
    unreal = sum((_q(x.unrealized_pnl) for x in pf.positions), Fraction(0))
    if -(_q(pf.realized_pnl_today) + unreal) * _100 >= eq * _q(cfg.max_daily_loss_pct):
        v.append("daily_loss_limit_reached")
    if -(_q(pf.realized_pnl_week) + unreal) * _100 >= eq * _q(cfg.max_weekly_loss_pct):
        v.append("weekly_loss_limit_reached")
    if (peak - eq) * _100 >= _q(cfg.max_drawdown_pct) * peak:
        v.append("max_drawdown_reached")
    return v


def stop_risk_violations(cost: Decimal, buy_fees: Decimal, qty: Decimal, stop: Decimal, fee_rate: Decimal,
                         budget: Decimal) -> list[str]:
    """Loss if the whole position (`qty`, cost plus `buy_fees`) were sold at `stop` paying the taker fee."""
    loss = _q(cost) + _q(buy_fees) - _q(qty) * _q(stop) * (1 - _q(fee_rate))
    return ["stop_risk_exceeds_budget"] if loss > _q(budget) else []
