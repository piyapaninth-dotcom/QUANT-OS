"""Pretend trades from the command line (D-045). Paper only: no network, no exchange account, no real money.

    python -m tradeplat.paper.cli buy BTCUSDT --stop 95000 --target 110000
    python -m tradeplat.paper.cli update      # fill orders, stops and targets (the live stream also does this)
    python -m tradeplat.paper.cli sell BTCUSDT
    python -m tradeplat.paper.cli cancel ORDER_ID   # a waiting buy
    python -m tradeplat.paper.cli status

Prices come only from what the market-data commands stored. The risk engine judges every buy, so a ticker older than
`max_data_age_seconds.price` is refused: run the download command first. Age is measured with the trusted exchange time
(D-039), never the computer's clock alone. Orders fill on a LATER closed candle.
"""
import argparse
import hashlib
import json
import os
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from decimal import ROUND_DOWN, Context, Decimal, InvalidOperation

from sqlalchemy import select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session, sessionmaker

from tradeplat.core.config import RiskConfig, Settings, TradingMode, load_risk_config
from tradeplat.core.identity import LOCAL_OPERATOR
from tradeplat.core.schemas import (
    Direction,
    Evidence,
    MarketSnapshot,
    MarketType,
    Regime,
    SymbolRules,
    TradeProposal,
)
from tradeplat.core.timeframes import Timeframe
from tradeplat.db import (
    AuditLog,
    MarketSymbolRow,
    SystemState,
    TickerRow,
    as_utc,
    audit,
    make_sessionmaker,
)
from tradeplat.market_data.clock_file import ClockFileTime
from tradeplat.market_data.health import TrustedTimeProvider
from tradeplat.market_data.models import Exchange
from tradeplat.market_data.repository import read_candles
from tradeplat.paper.exchange import LIVE, PaperExchange
from tradeplat.paper.fills import Bar, OrderType, Side
from tradeplat.paper.journal import GenesisIdentity, JournalError
from tradeplat.paper.journal_sql import SqlJournal
from tradeplat.paper.paper_config import PaperConfig, load_paper_config
from tradeplat.paper.portfolio import portfolio_view
from tradeplat.paper.readmodel import orders_view, project
from tradeplat.paper.rebuild import rebuild_exchange
from tradeplat.paper.recovery import operator_allowlist
from tradeplat.trading.rules import risk_budget_exact
from tradeplat.trading.sizing import floor_to_step, max_quantity


class Refused(ValueError):
    pass


def _open(sm: sessionmaker[Session], cfg: RiskConfig, paper: PaperConfig, now: datetime,
          new_cash: Decimal | None = None) -> PaperExchange:
    """The stored account, rebuilt and verified. `new_cash` allows creating it (only `buy` does)."""
    journal = SqlJournal.load(sm)
    if journal is not None and journal.entries:
        return rebuild_exchange(journal, cfg, paper.policy(), participation=paper.participation,
                                allowed=operator_allowlist(os.environ))
    if new_cash is None:
        raise Refused("there is no paper account yet: the first `buy` creates one")
    genesis = GenesisIdentity(cfg.sha256, paper.policy().fingerprint, new_cash, str(TradingMode.PAPER),
                              paper.participation)
    return PaperExchange(cfg, new_cash, now, paper.policy(), participation=paper.participation,
                         journal=SqlJournal.open(sm, genesis.hash))


def _killed(sm: sessionmaker[Session]) -> bool:
    with sm() as s:
        state = s.get(SystemState, 1)
        return bool(state and state.kill_switch)


def _last_stop(sm: sessionmaker[Session]) -> AuditLog | None:
    """The audit note of the latest emergency stop, released or not."""
    with sm() as s:
        return s.scalar(select(AuditLog).where(AuditLog.action == "kill_switch_engage")
                        .order_by(AuditLog.id.desc()).limit(1))


Say = Callable[[str], None]  # where messages go: the terminal here, the reply for the web form


def _cancel_stopped_buy(ex: PaperExchange, order_id: str, now: datetime, say: Say = print) -> None:
    ex.cancel(order_id, action_id=f"kill-{uuid.uuid4().hex[:12]}", at=now, actor=LOCAL_OPERATOR)
    say(f"kill switch: cancelled the waiting buy of {ex.orders[order_id].symbol}")


def _update(sm: sessionmaker[Session], ex: PaperExchange, timeframe: Timeframe, now: datetime,
            say: Say = print) -> None:
    """Feed every stored closed candle the account has not seen, for each symbol with a live order."""
    # Waiting buys must not fill during or after a stop; stops and targets of what is held stay.
    stopped, stop = _killed(sm), _last_stop(sm)
    reached = stop.detail.get("journal_seq") if stop else 0  # None: a stop recorded before notes carried it
    assert ex.journal is not None  # noqa: S101  (this command only works on the stored account)
    placed = {e.record[3]: entry.seq for entry in ex.journal.entries for e in entry.unit.evidence
              if e.stream == "order_event" and e.record[5] == 0}  # order id -> entry that created it
    for o in list(ex.orders.values()):
        if o.side is not Side.BUY or o.status not in LIVE:
            continue
        # without the entry number, fall back to the two clocks
        before = placed[o.order_id] <= reached if reached is not None else stop and o.created_at <= as_utc(stop.at)
        if stopped or before:
            _cancel_stopped_buy(ex, o.order_id, now, say)
    seen = len(ex.risk_events)
    for symbol in sorted({o.symbol for o in ex.orders.values() if o.status in LIVE}):
        tf = Timeframe(ex._bound_timeframe.get(symbol, timeframe))  # noqa: SLF001 - a symbol keeps its first one
        last = ex._checkpoint.get((symbol, tf.value))  # noqa: SLF001
        since = last or min(o.created_at for o in ex.orders.values() if o.symbol == symbol and o.status in LIVE)
        start_ms, count = int(since.timestamp() * 1000), 0
        while True:
            with sm() as s:
                page = read_candles(s, Exchange.BINANCE, symbol, tf, start_ms=start_ms)
            if not page:
                break
            for c in page:
                opened = datetime.fromtimestamp(c.open_time_ms / 1000, UTC)
                # a stop pressed while this runs must still beat a waiting buy, so ask again before each candle
                waiting = [o.order_id for o in ex.orders.values() if o.side is Side.BUY and o.status in LIVE]
                if waiting and _killed(sm):
                    for order_id in waiting:
                        _cancel_stopped_buy(ex, order_id, now, say)
                for f in ex.on_bar(Bar(symbol=symbol, timeframe=tf.value, open_time=opened,
                                       close_time=opened + timedelta(milliseconds=tf.duration_ms), open=c.open,
                                       high=c.high, low=c.low, close=c.close, volume=c.volume, closed=True)):
                    say(f"filled: {f.side} {f.qty} {symbol} at {f.price} (fee {f.fee})")
                count += 1
            start_ms = page[-1].open_time_ms + 1
        say(f"{symbol}: read {count} stored {tf.value} candle(s)")
    for event in ex.risk_events[seen:]:
        say(f"risk event for {event.trade_id}: " + ", ".join(event.violations))
    if ex.bar_gaps:
        say(f"warning: {len(ex.bar_gaps)} gap(s) in the candles; a stop inside a gap was not checked")


def _note(sm: sessionmaker[Session], action: str, say: Say = print, **detail: object) -> None:
    """The audit note for what the journal already holds: failing to write it must not read as a refusal."""
    try:
        with sm() as s, s.begin():
            audit(s, LOCAL_OPERATOR, action, **detail)
    except DBAPIError as e:
        say(f"warning: this command IS recorded, but its audit note could not be written ({type(e).__name__}). "
              "Do not repeat it; check `status`.")


def _cancel(sm: sessionmaker[Session], ex: PaperExchange, order_id: str, now: datetime) -> None:
    """Waiting buys only: cancelling a stop, target or sell would leave a holding unprotected."""
    order = ex.orders.get(order_id)
    if order is None or order.side is not Side.BUY or order.status not in LIVE:
        raise Refused("not a waiting buy order (see `status`); to leave a holding use `sell`")
    ex.cancel(order_id, action_id=uuid.uuid4().hex[:16], at=now, actor=LOCAL_OPERATOR)
    _note(sm, "paper_cancel", order_id=order_id)
    print(f"cancelled {order_id}")


def _earlier(sm: sessionmaker[Session], prefix: str) -> tuple[str, bool] | None:
    """(trade id, approved) of the recorded buy whose trade id starts with `prefix`."""
    journal = SqlJournal.load(sm)
    for entry in journal.entries if journal else []:
        for ev in entry.unit.evidence:
            if ev.stream == "submission" and str(ev.record[1]).startswith(prefix):
                return str(ev.record[1]), bool(ev.record[3])
    return None


def place_buy(sm: sessionmaker[Session], cfg: RiskConfig, paper: PaperConfig, a: argparse.Namespace,
              now: datetime, say: Say = print, request_id: str | None = None) -> int:
    """The one way a pretend buy is placed. A caller's `request_id` is recorded at most once: the same order again
    answers with the first outcome, a different order under the same id is refused."""
    symbol = a.symbol
    trade_id = f"manual-{uuid.uuid4().hex[:16]}"
    if request_id is not None:
        wanted = "|".join([symbol, *("" if x is None else f"{x.normalize():f}" for x in (a.stop, a.target, a.qty))])
        trade_id = f"web-{request_id}.{hashlib.sha256(wanted.encode()).hexdigest()[:16]}"
        if earlier := _earlier(sm, f"web-{request_id}."):
            if earlier[0] != trade_id:
                raise Refused("this request id was already used for a different order")
            say("this request was already received and " + ("accepted" if earlier[1] else "REJECTED by the risk engine")
                + "; nothing new was placed. See the Portfolio page for its current state.")
            return 0 if earlier[1] else 1
    stop_before = getattr(_last_stop(sm), "id", None)
    if _killed(sm):
        with sm() as s, s.begin():
            audit(s, LOCAL_OPERATOR, "paper_buy_refused", symbol=symbol, reason="kill_switch_engaged")
        raise Refused("the kill switch is engaged")
    with sm() as s:
        rules = s.get(MarketSymbolRow, (Exchange.BINANCE.value, symbol))
        ticker = s.get(TickerRow, (Exchange.BINANCE.value, symbol))
    if rules is None or ticker is None or ticker.bid is None or ticker.ask is None:
        raise Refused(f"no stored rules and price for {symbol}: run the download command first")
    if not rules.is_trading:
        raise Refused(f"{symbol} is not trading")
    entry, stop, target = ticker.ask, a.stop, a.target
    if not 0 < stop < entry < target:
        raise Refused(f"need stop < price < target; the stored price is {entry:f}")
    priced_at = (datetime.fromtimestamp(ticker.exchange_time_ms / 1000, UTC) if ticker.exchange_time_ms
                 else as_utc(ticker.fetched_at))

    ex = _open(sm, cfg, paper, now, new_cash=a.cash)
    _update(sm, ex, Timeframe(a.timeframe), now, say)
    marks = dict(ex._marks)  # noqa: SLF001
    equity = ex.portfolio_snapshot(marks, now).equity
    qty = a.qty
    if qty is None:  # 95% of the largest size the limits allow: the fill price differs a little and is checked again
        by_risk = max_quantity(risk_budget_exact(equity, cfg), entry, stop, cfg.taker_fee_rate, cfg.slippage_bps,
                               rules.step_size)
        cap = min(cfg.max_order_notional_usdt, equity * cfg.max_position_notional_pct / 100)
        largest = min(by_risk, Context(rounding=ROUND_DOWN).divide(cap, entry))
        qty = floor_to_step(largest * Decimal("0.95"), rules.step_size)
    if qty <= 0:
        raise Refused("the allowed size is zero")
    fee, slip = cfg.taker_fee_rate, cfg.slippage_bps / 10_000
    proposal = TradeProposal(
        trade_id=trade_id, symbol=symbol, market_type=MarketType.SPOT, direction=Direction.LONG,
        strategy_id="manual", strategy_version="1", timeframe=a.timeframe, market_regime=Regime.UNKNOWN,
        proposed_entry=entry, proposed_stop_loss=stop, proposed_take_profit=target, proposed_position_size=qty,
        estimated_risk=qty * (entry - stop + (entry + stop) * fee + entry * slip),
        estimated_fees=qty * (entry + target) * fee,
        expected_reward_to_risk=((target - entry) / (entry - stop)).quantize(Decimal("0.00000001")),
        confidence_score=0.0,
        supporting_evidence=[Evidence(claim="placed by hand by the local operator", source_id=f"manual:{trade_id}",
                                      observed_at=now)],
        contradictory_evidence=[], news_context="none", technical_context="none: manual order",
        volume_context="none: manual order", invalidation_conditions=["price reaches the stop loss"],
        data_timestamps={"price": priced_at}, agent_reports=[])
    market = MarketSnapshot(symbol=symbol, bid=ticker.bid, ask=ticker.ask, quote_volume_24h=ticker.quote_volume_24h,
                            rules=SymbolRules(tick_size=rules.tick_size, step_size=rules.step_size,
                                              min_qty=rules.min_qty, max_qty=rules.max_qty,
                                              min_notional=rules.min_notional))
    decision, order = ex.submit_entry(proposal, market, kind=OrderType.MARKET, now=now, marks=marks)
    _note(sm, "paper_buy", say, trade_id=trade_id, symbol=symbol, approved=decision.approved)
    if not decision.approved:
        say("REJECTED by the risk engine: " + ", ".join(decision.violations))
        return 1
    # a stop that arrived while this buy was being placed may have noted the journal before the buy was in it
    if order is not None and (_killed(sm) or getattr(_last_stop(sm), "id", None) != stop_before):
        try:
            _cancel_stopped_buy(ex, order.order_id, now, say)
        except DBAPIError as e:
            say(f"warning: the buy IS recorded and could not be cancelled ({type(e).__name__}). "
                  f"Do not repeat it; run `cancel {order.order_id}`.")
        return 1
    say(f"accepted: buy {qty:f} {symbol}, stop {stop:f}, target {target:f}, checked at price {entry:f}. "
          f"It is NOT filled yet: it fills after a later {a.timeframe} candle is stored. The live stream does that by "
          "itself; without it, download prices and run `update`.")
    return 0


def place_sell(sm: sessionmaker[Session], cfg: RiskConfig, paper: PaperConfig, symbol: str, timeframe: str,
               now: datetime, say: Say = print, request_id: str | None = None) -> None:
    """The one way a holding is sold: all of it, at market, on a later candle; its stop and target are cancelled at
    once. A caller's `request_id` sells at most once and never carries another symbol."""
    action_id = uuid.uuid4().hex[:16] if request_id is None else f"web-{request_id}"
    ex = _open(sm, cfg, paper, now)
    wanted = f"close:{symbol}:{action_id}"
    if wanted in ex.orders:
        say("this request was already received; nothing new was placed. See the Portfolio page for its current state.")
        return
    if any(oid.startswith("close:") and oid.endswith(f":{action_id}") for oid in ex.orders):
        raise Refused("this request id was already used for a different order")
    _update(sm, ex, Timeframe(timeframe), now, say)
    order = ex.close_position(symbol, now, action_id=action_id, actor=LOCAL_OPERATOR)
    if order.order_id != wanted:
        say(f"a sell of {symbol} is already waiting; nothing new was placed. It fills when newer prices are stored: "
            "keep the live stream running, or download prices and run `update`.")
        return
    _note(sm, "paper_sell", say, symbol=symbol)
    say(f"sell order placed for {symbol}. Until it fills there is NO stop loss. It fills when a newer price is stored: "
        "keep the live stream running, or download prices and run `update`.")


def auto_update(sm: sessionmaker[Session], cfg: RiskConfig, paper: PaperConfig, now: datetime,
                say: Say = print) -> None:
    """`update` without anyone typing it: the live stream calls this after it stored new candles. A failure changes
    nothing and is tried again with the next candle, so it never stops the stream."""
    def news(line: str) -> None:
        if ": read " not in line:  # said every minute; fills, cancels, risk events and gaps are the news
            say(line)

    try:
        journal = SqlJournal.load(sm)
        if journal is None or not journal.entries:
            return  # nobody has bought anything yet
        # shortcut: rebuilds the whole account each time, keep the account open when that takes seconds
        _update(sm, _open(sm, cfg, paper, now), Timeframe.M1, now, news)
    except (ValueError, RuntimeError, JournalError, OSError, DBAPIError) as e:
        say(f"paper update failed ({type(e).__name__}); trying again with the next candle")


def _amount(text: str) -> Decimal:
    try:
        value = Decimal(text)
    except InvalidOperation:
        raise argparse.ArgumentTypeError(f"not a number: {text}") from None
    if not value.is_finite() or value <= 0:
        raise argparse.ArgumentTypeError("must be above zero")
    return value


def main(argv: list[str] | None = None, *, clock: TrustedTimeProvider | None = None) -> int:
    parser = argparse.ArgumentParser(description="Pretend (paper) trades. No real money, no exchange account.")
    sub = parser.add_subparsers(dest="command", required=True)
    buy = sub.add_parser("buy", help="market buy with a stop loss and a take profit")
    buy.add_argument("symbol", type=str.upper)
    buy.add_argument("--stop", type=_amount, required=True)
    buy.add_argument("--target", type=_amount, required=True)
    buy.add_argument("--qty", type=_amount, help="default: the largest size the risk limits allow")
    buy.add_argument("--cash", type=_amount, default=Decimal("10000"),
                     help="starting pretend USDT, used only when the account is first created")
    sell = sub.add_parser("sell", help="sell the whole holding of a symbol")
    sell.add_argument("symbol", type=str.upper)
    update = sub.add_parser("update", help="let newly stored candles fill orders")
    cancel = sub.add_parser("cancel", help="cancel a waiting buy")
    cancel.add_argument("order_id")
    for p in (buy, sell, update, cancel):
        p.add_argument("--timeframe", default="1m", choices=[t.value for t in Timeframe])
    sub.add_parser("status", help="cash, holdings and waiting orders")
    a = parser.parse_args(argv)

    settings = Settings()
    try:
        trusted = (clock or ClockFileTime())()
        now = datetime.fromtimestamp(trusted / 1000, UTC) if isinstance(trusted, int) else None
        # a slow computer clock would let a sell fill on a candle from before it was placed
        if a.command in ("buy", "sell") and now is None:
            raise Refused("no trusted exchange time (older than 10 minutes, or none): run the download command first")
        now = now or datetime.now(UTC)  # cancel, update and status only; stops and targets never use it
        cfg = load_risk_config(settings.risk_config_path)
        paper = load_paper_config(settings.paper_config_path)
        sm = make_sessionmaker(settings.database_url)
        if a.command == "buy":
            return place_buy(sm, cfg, paper, a, now)
        if a.command == "status":
            journal = SqlJournal.load(sm)
            if journal is None:
                raise Refused("there is no paper account yet: the first `buy` creates one")
            view = portfolio_view(journal, cfg, paper.policy(), participation=paper.participation,
                                  allowed=operator_allowlist(os.environ), now=now)
            view["monitoring"] = "MANUAL without the live stream: checked only when buy, sell, cancel or update runs"
            view["last_processed_candle"] = {
                f"{symbol} {tf}": opened.isoformat()
                for (symbol, tf), opened in project(journal, operator_allowlist(os.environ)).checkpoints.items()}
            view["waiting_orders"] = [f"{o['order_id']}: {o['side']} {o['kind']} {o['remaining_qty']} {o['symbol']}"
                                      for o in orders_view(journal, operator_allowlist(os.environ))
                                      if o["status"] in LIVE]
            print(json.dumps(view, indent=2))
            return 0
        if a.command == "sell":
            place_sell(sm, cfg, paper, a.symbol, a.timeframe, now)
            return 0
        ex = _open(sm, cfg, paper, now)
        _update(sm, ex, Timeframe(a.timeframe), now)
        if a.command == "cancel":
            _cancel(sm, ex, a.order_id, now)
        return 0
    except (ValueError, RuntimeError, JournalError, OSError) as e:  # RuntimeError: outdated schema
        print(f"refused: {e}")
        return 1
    except DBAPIError as e:
        print(f"refused: the database could not be used ({type(e).__name__}); is `alembic upgrade head` done?")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
