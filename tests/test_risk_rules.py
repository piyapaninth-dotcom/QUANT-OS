"""Differential test: the extracted pure rules must give exactly what the pre-refactor inline code in `evaluate` gave
(frozen below, copied from commit c8534ac), for the same inputs, in the same order."""
import random
from decimal import Decimal as D

from tradeplat.core.schemas import PortfolioSnapshot, Position
from tradeplat.trading.rules import cash_violations, exposure_violations, loss_limit_violations

H = D(100)


def old_sections(symbol, notional, cash, pf, cfg):
    v, eq = [], pf.equity

    def pct(x):
        return x / eq * H

    if cash > pf.available_cash:
        v.append("insufficient_cash")
    existing = sum((x.notional for x in pf.positions), D(0))
    if pct(notional) > cfg.max_position_notional_pct:
        v.append("position_notional_too_large")
    if pct(existing + notional) > cfg.max_total_exposure_pct:
        v.append("total_exposure_too_large")
    if len(pf.positions) >= cfg.max_concurrent_positions:
        v.append("max_concurrent_positions")
    sym_exp = sum((x.notional for x in pf.positions if x.symbol == symbol), D(0)) + notional
    if pct(sym_exp) > cfg.max_symbol_concentration_pct:
        v.append("symbol_concentration_too_high")
    for group in cfg.correlation_groups:
        if symbol in group:
            g_exp = sum((x.notional for x in pf.positions if x.symbol in group), D(0)) + notional
            if pct(g_exp) > cfg.max_correlated_exposure_pct:
                v.append("correlated_exposure_too_high")
    unreal = sum((x.unrealized_pnl for x in pf.positions), D(0))
    if -(pf.realized_pnl_today + unreal) >= eq * cfg.max_daily_loss_pct / H:
        v.append("daily_loss_limit_reached")
    if -(pf.realized_pnl_week + unreal) >= eq * cfg.max_weekly_loss_pct / H:
        v.append("weekly_loss_limit_reached")
    if (pf.peak_equity - eq) / pf.peak_equity * H >= cfg.max_drawdown_pct:
        v.append("max_drawdown_reached")
    return v


def test_extracted_rules_equal_the_old_inline_code(cfg):
    rng = random.Random(5)  # noqa: S311
    groups = [s for g in cfg.correlation_groups for s in g]
    symbols = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "XRPUSDT", *groups]
    seen = set()
    for _ in range(4000):
        eq = D(rng.randint(1_000, 100_000))
        positions = [Position(symbol=rng.choice(symbols), notional=D(rng.randint(1, int(eq))),
                              unrealized_pnl=D(rng.randint(-int(eq) // 5, int(eq) // 5)))
                     for _ in range(rng.randint(0, 6))]
        pf = PortfolioSnapshot(equity=eq, available_cash=D(rng.randint(0, int(eq))),
                               peak_equity=eq + D(rng.randint(0, int(eq) // 3)),
                               realized_pnl_today=D(rng.randint(-int(eq) // 10, int(eq) // 10)),
                               realized_pnl_week=D(rng.randint(-int(eq) // 8, int(eq) // 8)), positions=positions)
        sym, notional, cash = rng.choice(symbols), D(rng.randint(1, int(eq))), D(rng.randint(1, int(eq)))
        new = (cash_violations(cash, pf.available_cash) + exposure_violations(sym, notional, pf, cfg)
               + loss_limit_violations(pf, cfg))
        assert new == old_sections(sym, notional, cash, pf, cfg)
        seen.update(new)
    assert len(seen) >= 8  # the random inputs really reach most rules, so equality is meaningful


def test_rules_agree_with_the_old_code_exactly_at_every_limit(cfg):
    """Random inputs almost never land exactly on a limit, so build the equal-to-limit cases on purpose."""
    sym = "BTCUSDT"
    dd = cfg.max_drawdown_pct
    eq = (H - dd) * 1000  # peak = 100000 gives a drawdown of exactly max_drawdown_pct
    limits = (cfg.max_position_notional_pct, cfg.max_total_exposure_pct, cfg.max_symbol_concentration_pct)
    for peak_delta in (D(-1), D(0), D(1)):
        for limit in limits:
            for d in (D(-1), D(0), D(1)):
                for cash_d in (D(-1), D(0), D(1)):
                    pf = PortfolioSnapshot(equity=eq, available_cash=D(5000), peak_equity=H * 1000 + peak_delta,
                                           realized_pnl_today=-eq * cfg.max_daily_loss_pct / H + d,
                                           realized_pnl_week=-eq * cfg.max_weekly_loss_pct / H + d)
                    notional = limit * eq / H + d
                    cash = D(5000) + cash_d
                    new = (cash_violations(cash, pf.available_cash) + exposure_violations(sym, notional, pf, cfg)
                           + loss_limit_violations(pf, cfg))
                    assert new == old_sections(sym, notional, cash, pf, cfg)
    # the intended boundary behaviour itself: a drawdown exactly at the limit is a violation, one unit below is not
    at = PortfolioSnapshot(equity=eq, available_cash=D(1), peak_equity=H * 1000, realized_pnl_today=D(0),
                           realized_pnl_week=D(0))
    assert "max_drawdown_reached" in loss_limit_violations(at, cfg)
    assert "max_drawdown_reached" not in loss_limit_violations(at.model_copy(update={"peak_equity": H * 1000 - 1}), cfg)
    assert exposure_violations(sym, cfg.max_total_exposure_pct * eq / H, at, cfg).count("total_exposure_too_large") == 0
    assert "total_exposure_too_large" in exposure_violations(sym, cfg.max_total_exposure_pct * eq / H + 1, at, cfg)


def test_stop_risk_rule_is_exact_at_the_budget():
    from tradeplat.trading.rules import stop_risk_violations

    # bought 1 for 100 + 1 fee, stop 90, fee 0.1%: loss = 101 - 90*0.999 = 11.09
    args = (D(100), D(1), D(1), D(90), D("0.001"))
    assert stop_risk_violations(*args, D("11.09")) == []
    assert stop_risk_violations(*args, D("11.08")) == ["stop_risk_exceeds_budget"]
