from datetime import timedelta
from decimal import Decimal as D

import pytest

from tests.conftest import NOW, proposal_dict
from tradeplat.core.config import TradingMode
from tradeplat.core.schemas import Position, TradeProposal
from tradeplat.trading.risk import evaluate


def run(cfg, pf, mkt, mode=TradingMode.PAPER, kill=False, **over):
    return evaluate(TradeProposal(**proposal_dict(**over)), pf, mkt, cfg, mode=mode, kill_switch=kill, now=NOW)


def test_clean_proposal_approved(cfg, portfolio, market):
    d = run(cfg, portfolio, market)
    assert d.approved, d.violations
    assert d.max_quantity == D("0.043")
    assert d.notional == D("1000.000")
    assert d.margin_required == D("500")
    assert d.risk_config_sha256 == cfg.sha256


def test_leverage_does_not_change_loss(cfg, portfolio, market):
    a = run(cfg, portfolio, market, leverage=1)
    b = run(cfg, portfolio, market, leverage=3)
    assert a.estimated_loss_at_stop == b.estimated_loss_at_stop
    assert a.max_quantity == b.max_quantity


def has(d, prefix):
    return any(v.startswith(prefix) for v in d.violations)


@pytest.mark.parametrize("over,expected", [
    ({"proposed_position_size": "0.044"}, "size_exceeds_risk_budget"),
    ({"proposed_position_size": "0.0105"}, "quantity_not_multiple_of_step"),
    ({"proposed_entry": "100000.05"}, "price_not_multiple_of_tick"),
    ({"leverage": 5}, "leverage_above_max"),
    ({"data_timestamps": {"price": NOW - timedelta(seconds=61)}}, "stale_data:price"),
    ({"data_timestamps": {"funding": NOW}}, "missing_price_timestamp"),
    ({"data_timestamps": {"price": NOW + timedelta(minutes=5)}}, "future_timestamp"),
    ({"symbol": "ETHUSDT"}, "market_snapshot_symbol_mismatch"),
])
def test_proposal_violations(cfg, portfolio, market, over, expected):
    d = run(cfg, portfolio, market, **over)
    assert not d.approved and has(d, expected), d.violations


def test_below_min_notional(cfg, portfolio, market):
    market.rules.min_notional = D("100.1")  # 0.001 * 100000 = 100 exactly
    assert has(run(cfg, portfolio, market, proposed_position_size="0.001"), "below_min_notional")


def test_kill_switch_rejects(cfg, portfolio, market):
    assert has(run(cfg, portfolio, market, kill=True), "kill_switch_engaged")


@pytest.mark.parametrize("mode", ["LIVE", "TESTNET"])
def test_non_simulated_mode_rejected(cfg, portfolio, market, mode):
    # Even a caller that bypasses the TradingMode enum gets no decision at all outside simulation.
    with pytest.raises(ValueError, match="non-simulated mode"):
        run(cfg, portfolio, market, mode=mode)


@pytest.mark.parametrize("mode", list(TradingMode))
def test_simulated_modes_allowed(cfg, portfolio, market, mode):
    assert run(cfg, portfolio, market, mode=mode).approved


def test_duplicate_trade_id(cfg, portfolio, market):
    portfolio.seen_trade_ids.add("t-00000001")
    assert has(run(cfg, portfolio, market), "duplicate_trade_id")


def test_same_symbol_direction_open(cfg, portfolio, market):
    portfolio.positions.append(Position(symbol="BTCUSDT", direction="LONG", notional=D(100)))
    assert has(run(cfg, portfolio, market), "same_symbol_direction_already_open")


def test_spread_and_volume(cfg, portfolio, market):
    market.bid = D("99900")
    market.quote_volume_24h = D(1)
    d = run(cfg, portfolio, market)
    assert has(d, "spread_too_wide") and has(d, "insufficient_24h_volume")


def test_exposure_limits(cfg, portfolio, market):
    portfolio.positions += [
        Position(symbol="ETHUSDT", direction="LONG", notional=D(2000)),
        Position(symbol="SOLUSDT", direction="SHORT", notional=D(2000)),
        Position(symbol="ADAUSDT", direction="LONG", notional=D(1500)),
    ]
    d = run(cfg, portfolio, market)
    for v in ("total_exposure_too_large", "max_concurrent_positions", "correlated_exposure_too_high"):
        assert has(d, v), d.violations


def test_symbol_concentration(cfg, portfolio, market):
    portfolio.positions.append(Position(symbol="BTCUSDT", direction="SHORT", notional=D(2000)))
    assert has(run(cfg, portfolio, market), "symbol_concentration_too_high")


def test_loss_limits(cfg, portfolio, market):
    portfolio.realized_pnl_today = D(-200)
    portfolio.realized_pnl_week = D(-500)
    portfolio.peak_equity = D(12_000)
    d = run(cfg, portfolio, market)
    for v in ("daily_loss_limit_reached", "weekly_loss_limit_reached", "max_drawdown_reached"):
        assert has(d, v), d.violations


def test_insufficient_margin(cfg, portfolio, market):
    portfolio.available_margin = D(100)
    assert has(run(cfg, portfolio, market), "insufficient_margin")


def test_liquidation_too_close(cfg, portfolio, market):
    # 3x long: liq ~ 66.7% of entry -> distance 33.4k; stop 20k away needs 40k buffer -> reject
    d = run(cfg, portfolio, market, leverage=3, proposed_stop_loss="80000", proposed_position_size="0.001")
    assert has(d, "liquidation_too_close_to_stop"), d.violations


def test_all_violations_reported_not_just_first(cfg, portfolio, market):
    d = run(cfg, portfolio, market, kill=True, leverage=5, proposed_position_size="0.044")
    assert len(d.violations) >= 3
