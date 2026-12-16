"""Pure portfolio risk rules shared by the M4 submission check (`evaluate`) and the M5 fill-time check.
No I/O, no state: the same inputs always give the same violation codes, in a fixed order."""
from decimal import Decimal

from tradeplat.core.config import RiskConfig
from tradeplat.core.schemas import PortfolioSnapshot

HUNDRED = Decimal(100)


def risk_budget(equity: Decimal, cfg: RiskConfig) -> Decimal:
    """The most one trade may lose, as set by `max_risk_per_trade_pct` of the equity it is judged against."""
    return equity * cfg.max_risk_per_trade_pct / HUNDRED


def cash_violations(cash_required: Decimal, available_cash: Decimal) -> list[str]:
    return ["insufficient_cash"] if cash_required > available_cash else []


def exposure_violations(symbol: str, notional: Decimal, pf: PortfolioSnapshot, cfg: RiskConfig) -> list[str]:
    """Exposure the portfolio would have after adding `notional` of `symbol`."""
    v: list[str] = []
    eq = pf.equity

    def pct(x: Decimal) -> Decimal:
        return x / eq * HUNDRED

    existing = sum((x.notional for x in pf.positions), Decimal(0))
    if pct(notional) > cfg.max_position_notional_pct:
        v.append("position_notional_too_large")
    if pct(existing + notional) > cfg.max_total_exposure_pct:
        v.append("total_exposure_too_large")
    if len(pf.positions) >= cfg.max_concurrent_positions:
        v.append("max_concurrent_positions")
    sym_exp = sum((x.notional for x in pf.positions if x.symbol == symbol), Decimal(0)) + notional
    if pct(sym_exp) > cfg.max_symbol_concentration_pct:
        v.append("symbol_concentration_too_high")
    for group in cfg.correlation_groups:
        if symbol in group:
            g_exp = sum((x.notional for x in pf.positions if x.symbol in group), Decimal(0)) + notional
            if pct(g_exp) > cfg.max_correlated_exposure_pct:
                v.append("correlated_exposure_too_high")
    return v


def loss_limit_violations(pf: PortfolioSnapshot, cfg: RiskConfig) -> list[str]:
    """Daily and weekly loss (unrealized counts) and drawdown from peak equity."""
    v: list[str] = []
    eq = pf.equity
    unreal = sum((x.unrealized_pnl for x in pf.positions), Decimal(0))
    if -(pf.realized_pnl_today + unreal) >= eq * cfg.max_daily_loss_pct / HUNDRED:
        v.append("daily_loss_limit_reached")
    if -(pf.realized_pnl_week + unreal) >= eq * cfg.max_weekly_loss_pct / HUNDRED:
        v.append("weekly_loss_limit_reached")
    if (pf.peak_equity - eq) / pf.peak_equity * HUNDRED >= cfg.max_drawdown_pct:
        v.append("max_drawdown_reached")
    return v


def stop_risk_violations(cost: Decimal, buy_fees: Decimal, qty: Decimal, stop: Decimal, fee_rate: Decimal,
                         budget: Decimal) -> list[str]:
    """Loss if the whole position (`qty`, cost plus `buy_fees`) were sold at `stop` paying the taker fee."""
    loss = cost + buy_fees - qty * stop * (1 - fee_rate)
    return ["stop_risk_exceeds_budget"] if loss > budget else []
