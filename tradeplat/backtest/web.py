"""One on-request backtest of stored candles for the Strategy Lab page. Read-only: nothing is saved or traded."""
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from tradeplat.backtest.adapter import BacktestMarket
from tradeplat.backtest.dataset import DatasetError, DatasetSnapshot
from tradeplat.backtest.split import PeriodResult, evaluate_split, make_split
from tradeplat.core.config import RiskConfig
from tradeplat.core.schemas import SymbolRules
from tradeplat.core.timeframes import Timeframe
from tradeplat.db import CandleRow, MarketSymbolRow
from tradeplat.market_data.models import Exchange
from tradeplat.paper.fills import Bar
from tradeplat.paper.numeric import NumericPolicy
from tradeplat.strategies.trend import STRATEGY_ID, TrendFollowing, TrendFollowingConfig

# shortcut: the run time grows with the square of the candle count; raise this once indicators update incrementally
MAX_CANDLES = 500
MIN_CANDLES = 200
WARMUP_BARS = 50  # the slow average needs this many before it has a value
SPREAD_BPS = Decimal(1)  # an assumption: candles carry no bid or ask
START_CASH = Decimal(10_000)  # pretend money

_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def _bars(s: Session, symbol: str, tf: Timeframe) -> list[Bar]:
    """The newest unbroken run of stored (closed) candles, oldest first."""
    rows = s.scalars(select(CandleRow).where(
        CandleRow.exchange == Exchange.BINANCE.value, CandleRow.symbol == symbol, CandleRow.timeframe == tf.value
    ).order_by(CandleRow.open_time_ms.desc()).limit(MAX_CANDLES)).all()
    run = list(rows[:1])
    for row in rows[1:]:
        if run[-1].open_time_ms - row.open_time_ms != tf.duration_ms:
            break
        run.append(row)
    step = timedelta(milliseconds=tf.duration_ms)
    return [Bar(symbol=symbol, timeframe=tf.value, open_time=(at := _EPOCH + timedelta(milliseconds=r.open_time_ms)),
                close_time=at + step, open=r.open, high=r.high, low=r.low, close=r.close, volume=r.volume,
                closed=True) for r in reversed(run)]


def _percent(x: Decimal | None) -> str:
    return "no value" if x is None else f"{x * 100:.2f}%"


def _period(p: PeriodResult) -> dict[str, Any]:
    out: dict[str, Any] = {"status": p.status, "candles": p.scored_bars, "trades": len(p.trade_pnl),
                           "orders_approved": p.run.approved, "orders_rejected": p.run.rejected,
                           "open_position": p.open_position, "metrics": None}
    if p.metrics is not None:
        m = asdict(p.metrics)
        out["metrics"] = {k: _percent(m[k]) for k in (
            "net_return", "gross_return", "benchmark_return", "max_drawdown", "win_rate")}
    return out


def run(engine: Engine, symbol: str, tf: Timeframe, cfg: RiskConfig, policy: NumericPolicy) -> dict[str, Any]:
    with Session(engine) as s:
        row = s.get(MarketSymbolRow, (Exchange.BINANCE.value, symbol))
        if row is None:
            raise DatasetError(f"no trading rules are stored for {symbol}: run the download command first")
        rules = SymbolRules(tick_size=row.tick_size, step_size=row.step_size, min_qty=row.min_qty,
                            max_qty=row.max_qty, min_notional=row.min_notional)
        bars = _bars(s, symbol, tf)
    if len(bars) < MIN_CANDLES:
        raise DatasetError(f"only {len(bars)} unbroken {tf.value} candles are stored; {MIN_CANDLES} are needed")
    data = DatasetSnapshot.build(bars, source="stored:binance", label=f"{symbol} {tf.value}")
    split = make_split(data, bars[len(bars) * 7 // 10 - 1].close_time, WARMUP_BARS)
    cash = min(START_CASH, policy.max_initial_cash)
    result = evaluate_split(data, split, strategy=TrendFollowing(), config=TrendFollowingConfig(STRATEGY_ID, "1", 1),
                            market=BacktestMarket(symbol, rules, SPREAD_BPS), cfg=cfg, initial_cash=cash,
                            policy=policy)
    return {"symbol": symbol, "timeframe": tf.value, "strategy": STRATEGY_ID,
            "from": bars[0].open_time.isoformat(), "to": bars[-1].close_time.isoformat(), "candles": len(bars),
            "start_cash": str(cash), "fee_rate": str(cfg.taker_fee_rate), "slippage_bps": str(cfg.slippage_bps),
            "assumed_spread_bps": str(SPREAD_BPS),
            "earlier": _period(result.in_sample), "later": _period(result.out_of_sample)}
