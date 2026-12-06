"""Deterministic risk engine. No AI, no I/O. Every rule runs; every violation is reported."""
from datetime import datetime
from decimal import Decimal

from tradeplat.core.config import SIMULATED_MODES, RiskConfig, TradingMode
from tradeplat.core.schemas import Direction, MarketSnapshot, MarketType, PortfolioSnapshot, RiskDecision, TradeProposal
from tradeplat.trading.sizing import BPS, cash_required, loss_per_unit, max_quantity

HUNDRED = Decimal(100)


def evaluate(p: TradeProposal, pf: PortfolioSnapshot, mkt: MarketSnapshot, cfg: RiskConfig, *,
             mode: TradingMode, kill_switch: bool, now: datetime) -> RiskDecision:
    if mode not in SIMULATED_MODES:
        # Fail closed: no decision object at all outside simulation (D-002). Callers treat errors as rejection.
        raise ValueError(f"non-simulated mode {mode!r}: paper trading only")
    v: list[str] = []
    eq = pf.equity

    def pct(x: Decimal) -> Decimal:
        return x / eq * HUNDRED

    if kill_switch:
        v.append("kill_switch_engaged")
    if mkt.symbol != p.symbol:
        v.append("market_snapshot_symbol_mismatch")

    # Scope (D-011). The schema already enforces these; re-checked here so the engine never trusts its input.
    if p.market_type != MarketType.SPOT:
        v.append(f"unsupported_market_type:{p.market_type}")
    if p.direction != Direction.LONG:
        v.append("short_selling_not_allowed")

    # Duplicates
    if p.trade_id in pf.seen_trade_ids:
        v.append("duplicate_trade_id")
    if any(x.symbol == p.symbol for x in pf.positions):
        v.append("symbol_already_held")

    # Data freshness
    if "price" not in p.data_timestamps:
        v.append("missing_price_timestamp")
    for key, ts in p.data_timestamps.items():
        limit = cfg.max_data_age_seconds.get(key, cfg.max_data_age_seconds["default"])
        age = (now - ts).total_seconds()
        if age > limit:
            v.append(f"stale_data:{key}:{int(age)}s>{limit}s")
        elif age < -5:
            v.append(f"future_timestamp:{key}")

    # Market quality
    mid = (mkt.bid + mkt.ask) / 2
    if mkt.ask < mkt.bid:
        v.append("crossed_book")
    elif (mkt.ask - mkt.bid) / mid * BPS > cfg.max_spread_bps:
        v.append("spread_too_wide")
    if mkt.quote_volume_24h < cfg.min_24h_quote_volume_usdt:
        v.append("insufficient_24h_volume")

    # Sizing
    r = mkt.rules
    budget = eq * cfg.max_risk_per_trade_pct / HUNDRED
    max_qty = max_quantity(budget, p.proposed_entry, p.proposed_stop_loss,
                           cfg.taker_fee_rate, cfg.slippage_bps, r.step_size)
    qty = p.proposed_position_size
    notional = qty * p.proposed_entry
    loss = qty * loss_per_unit(p.proposed_entry, p.proposed_stop_loss, cfg.taker_fee_rate, cfg.slippage_bps)
    if qty > max_qty:
        v.append(f"size_exceeds_risk_budget:{qty}>{max_qty}")
    if qty % r.step_size != 0:
        v.append("quantity_not_multiple_of_step")
    if p.proposed_entry % r.tick_size or p.proposed_stop_loss % r.tick_size or p.proposed_take_profit % r.tick_size:
        v.append("price_not_multiple_of_tick")
    if qty < r.min_qty:
        v.append("below_min_qty")
    if qty > r.max_qty:
        v.append("above_max_qty")
    if notional < r.min_notional:
        v.append("below_min_notional")
    if notional > cfg.max_order_notional_usdt:
        v.append("order_notional_too_large")

    # Cash (spot: no leverage, the full cost incl. fee and slippage must be available)
    cash = cash_required(qty, p.proposed_entry, cfg.taker_fee_rate, cfg.slippage_bps)
    if cash > pf.available_cash:
        v.append("insufficient_cash")

    # Exposure
    existing = sum((x.notional for x in pf.positions), Decimal(0))
    if pct(notional) > cfg.max_position_notional_pct:
        v.append("position_notional_too_large")
    if pct(existing + notional) > cfg.max_total_exposure_pct:
        v.append("total_exposure_too_large")
    if len(pf.positions) >= cfg.max_concurrent_positions:
        v.append("max_concurrent_positions")
    sym_exp = sum((x.notional for x in pf.positions if x.symbol == p.symbol), Decimal(0)) + notional
    if pct(sym_exp) > cfg.max_symbol_concentration_pct:
        v.append("symbol_concentration_too_high")
    for group in cfg.correlation_groups:
        if p.symbol in group:
            g_exp = sum((x.notional for x in pf.positions if x.symbol in group), Decimal(0)) + notional
            if pct(g_exp) > cfg.max_correlated_exposure_pct:
                v.append("correlated_exposure_too_high")

    # Loss limits (unrealized counts toward today and this week)
    unreal = sum((x.unrealized_pnl for x in pf.positions), Decimal(0))
    if -(pf.realized_pnl_today + unreal) >= eq * cfg.max_daily_loss_pct / HUNDRED:
        v.append("daily_loss_limit_reached")
    if -(pf.realized_pnl_week + unreal) >= eq * cfg.max_weekly_loss_pct / HUNDRED:
        v.append("weekly_loss_limit_reached")
    if (pf.peak_equity - eq) / pf.peak_equity * HUNDRED >= cfg.max_drawdown_pct:
        v.append("max_drawdown_reached")

    return RiskDecision(
        trade_id=p.trade_id, approved=not v, violations=v, max_quantity=max_qty, notional=notional,
        estimated_loss_at_stop=loss, cash_required=cash,
        risk_config_sha256=cfg.sha256, mode=mode, evaluated_at=now,
    )
