"""Strategy-to-proposal adapter (M6-S4-B). Offline, deterministic, long-only; it creates no orders by itself.

    View --view_to_context--> MarketContext --strategy.evaluate--> Signal --signal_to_intent--> Intent
    Intent --run_backtest--> PaperExchange.submit_entry (the risk engine, the ONLY approval authority)

* Only `View.history(symbol)` is read: never the dataset, the feed or a later batch. Indicators are recomputed from the
  published bars at every view (shortcut: O(n^2) over a run; fine for research sizes, upgrade to incremental later).
* One timeframe, one strategy, one symbol. A config that needs a higher timeframe, or any strategy without a registered
  input builder, is refused with a fixed code, never approximated.
* Entry is a LIMIT at the upper entry-zone boundary rounded DOWN to the tick (no MARKET mode). The stop and the first
  take-profit are also rounded DOWN to the tick (a wider stop and a nearer target: both conservative). The levels must
  keep stop < entry < target and the entry must stay inside the zone, otherwise INVALID_LEVELS.
* Size = the existing exact `max_quantity` for the risk budget, made smaller when that would break the position or order
  notional limit (to 95% of the limit, as a pretend buy does). The adapter never lowers risk checks or replaces them:
  min size, notional, exposure, cash, freshness and spread rules are judged by `submit_entry` and rejections are stored
  by the exchange. A size of zero steps gives ZERO_SIZE and no order.
* Market inputs are NOT fabricated: bid/ask are the last close +/- half of a spread the CALLER declares in
  `BacktestMarket.spread_bps` (an explicit assumption, there is no order book in OHLCV), and the 24 h quote volume is
  the sum of close x volume over the published bars closing in the last 24 h (an understatement while history is short).
* Confidence is copied into the proposal as a descriptive field. It is never a probability and never a sizing input.
* The proposal's only data timestamp is "price" = when the decision candle became available (close + settle margin),
  which is also the submission time, so the data-freshness rule is honest, not trivially satisfied. The signal's own
  data stamps, fingerprints and ids are kept in `SignalRecord`, and `agent_reports` carries the signal id and content
  fingerprint. The order expires at the signal's expiry. trade_id = SHA-256(signal id, content fingerprint): a replay is
  idempotent and a changed decision is a different trade, never an overwrite.
* Evidence is mapped one to one from the signal (claim = its explanation, source_id = exchange, symbol, timeframe,
  category, name, candle open and a series fingerprint prefix). Nothing is invented: a signal with no supporting
  evidence, no source fingerprint, no invalidation condition, or evidence that was not yet available gives
  MISSING_PROVENANCE.
The decider and the runner must use the same settle margin (the decider's `settle_margin` and run_backtest's).
"""
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from enum import StrEnum
from fractions import Fraction
from typing import Any

from pydantic import ValidationError

from tradeplat.analytics.errors import AnalyticsError
from tradeplat.analytics.mtf import AlignReason
from tradeplat.analytics.series import build_series
from tradeplat.backtest.feed import View
from tradeplat.backtest.runner import Intent
from tradeplat.core.config import RiskConfig
from tradeplat.core.schemas import Direction as ProposalDirection
from tradeplat.core.schemas import Evidence as ProposalEvidence
from tradeplat.core.schemas import MarketSnapshot, MarketType, PortfolioSnapshot, SymbolRules, TradeProposal
from tradeplat.core.timeframes import Timeframe
from tradeplat.market_data.models import Candle, Exchange
from tradeplat.paper.exchange import LIVE, PaperExchange
from tradeplat.paper.fills import Bar, OrderType, exact_decimal
from tradeplat.strategies.base import BaseStrategy
from tradeplat.strategies.canonical import sha256_hex
from tradeplat.strategies.config import StrategyConfig
from tradeplat.strategies.context import MarketContext, TimeframeInputs, build_context
from tradeplat.strategies.contract import Evidence, NoSignal, NoSignalReason, Signal
from tradeplat.strategies.errors import StrategyError
from tradeplat.strategies.trend import TrendFollowingConfig
from tradeplat.strategies.trend import build_inputs as trend_inputs
from tradeplat.trading.rules import risk_budget_exact
from tradeplat.trading.sizing import floor_to_step, max_quantity

_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_MS = timedelta(milliseconds=1)
ADAPTER_VERSION = 3  # bump when a change alters a result; 2: size fits the limits; 3: LOOKBACK_BARS
# the strategy reads at most this many newest bars, so a long run costs the same per candle as a short one
LOOKBACK_BARS = 500
_BUILDERS: dict[type, Callable[[Any, Any], TimeframeInputs]] = {TrendFollowingConfig: trend_inputs}


class Diag(StrEnum):
    """Fixed diagnostic codes: why a view produced no intent."""
    NO_SIGNAL = "no_signal"
    UNSUPPORTED_STRATEGY = "unsupported_strategy"
    UNSUPPORTED_MULTI_TIMEFRAME = "unsupported_multi_timeframe"
    CONTEXT_UNAVAILABLE = "context_unavailable"
    EXPIRED_SIGNAL = "expired_signal"
    MISSING_PROVENANCE = "missing_provenance"
    INVALID_LEVELS = "invalid_levels"
    ZERO_SIZE = "zero_size"
    INVALID_PROPOSAL = "invalid_proposal"
    DUPLICATE_SIGNAL = "duplicate_signal"
    POSITION_HELD = "position_held"
    ORDER_PENDING = "order_pending"


class AdapterError(ValueError):
    def __init__(self, code: Diag) -> None:
        super().__init__(code.value)
        self.code = code


@dataclass(frozen=True)
class BacktestMarket:
    """What the adapter may assume about one symbol's market. `spread_bps` is a declared assumption, not data."""
    symbol: str
    rules: SymbolRules
    spread_bps: Decimal

    def __post_init__(self) -> None:
        if not isinstance(self.spread_bps, Decimal) or not self.spread_bps.is_finite() or self.spread_bps < 0:
            raise ValueError("spread_bps must be a finite non-negative Decimal")


@dataclass(frozen=True)
class Diagnostic:
    at: datetime
    code: Diag
    signal_id: str | None = None


@dataclass(frozen=True)
class SignalRecord:
    """Everything about a submitted signal that the proposal itself cannot carry."""
    at: datetime
    signal_id: str
    content_fingerprint: str
    trade_id: str
    data_timestamps: tuple[tuple[str, int], ...]
    source_fingerprints: tuple[tuple[str, str], ...]
    expires_at_ms: int


def _ms(t: datetime) -> int:
    return (t.astimezone(UTC) - _EPOCH) // _MS


def _at(ms: int) -> datetime:
    return _EPOCH + ms * _MS


def _plain(d: Decimal) -> Decimal:
    return Decimal(format(d, "f"))  # exact, ignores the ambient context; no exponent form for the Candle model


def _candle(bar: Bar, venue: Exchange) -> Candle:
    return Candle(exchange=venue, symbol=bar.symbol, timeframe=Timeframe(bar.timeframe),
                  open_time_ms=_ms(bar.open_time), open=_plain(bar.open), high=_plain(bar.high),
                  low=_plain(bar.low), close=_plain(bar.close), volume=_plain(bar.volume),
                  source="backtest:view", fetched_at=bar.close_time)


def view_to_context(view: View, symbol: str, config: StrategyConfig, *, settle_ms: int = 0,
                    venue: Exchange = Exchange.BINANCE) -> MarketContext:
    """The strategy's MarketContext from the bars published so far. Raises AdapterError with a fixed code."""
    builder = _BUILDERS.get(type(config))
    if builder is None:
        raise AdapterError(Diag.UNSUPPORTED_STRATEGY)
    if getattr(config, "require_higher_timeframe", False) is not False:
        raise AdapterError(Diag.UNSUPPORTED_MULTI_TIMEFRAME)
    bars = view.history(symbol)[-LOOKBACK_BARS:]
    if not bars or bars[-1] not in view.last_batch or any(not b.closed or b.close_time > view.now for b in bars):
        raise AdapterError(Diag.CONTEXT_UNAVAILABLE)  # nothing yet, or this symbol did not close at this view
    as_of = _ms(view.now) + settle_ms
    try:
        series = build_series([_candle(b, venue) for b in bars], as_of, settle_ms)
        return build_context(builder(series, config), as_of_ms=as_of)
    except (AnalyticsError, StrategyError, ValueError):
        raise AdapterError(Diag.CONTEXT_UNAVAILABLE) from None


def indicators_ready(bars: Sequence[Bar], config: StrategyConfig, *, settle_ms: int = 0,
                     venue: Exchange = Exchange.BINANCE) -> bool:
    """True when every indicator the strategy reads has a value after exactly these bars (its real warm-up need).
    Pivot structure is not part of it: whether a pivot exists depends on the prices, not on the bar count."""
    builder = _BUILDERS.get(type(config))
    if builder is None:
        raise AdapterError(Diag.UNSUPPORTED_STRATEGY)
    series = build_series([_candle(b, venue) for b in bars], _ms(bars[-1].close_time) + settle_ms, settle_ms)
    return all(len(i.values) > 0 and i.values[-1] is not None for i in builder(series, config).indicators)


def _evidence(signal: Signal, e: Evidence, fingerprints: dict[str, str]) -> ProposalEvidence:
    fp = fingerprints[e.source_timeframe.value]
    source = (f"{signal.exchange}:{signal.symbol}:{e.source_timeframe.value}:{e.category.value}:{e.name}"
              f":{e.source_candle_open_ms}:{fp[:16]}")
    return ProposalEvidence(claim=e.explanation, source_id=source, observed_at=_at(e.available_at_ms))


def _market(view: View, market: BacktestMarket) -> MarketSnapshot:
    hist = view.history(market.symbol)
    close = Fraction(hist[-1].close)
    half = Fraction(market.spread_bps) / 20_000
    day = view.now - timedelta(hours=24)
    quote = sum((Fraction(b.close) * Fraction(b.volume) for b in hist if b.close_time > day), Fraction(0))
    return MarketSnapshot(symbol=market.symbol, bid=exact_decimal(close * (1 - half)),
                          ask=exact_decimal(close * (1 + half)), quote_volume_24h=exact_decimal(quote),
                          rules=market.rules)


def signal_to_intent(signal: Signal, view: View, portfolio: PortfolioSnapshot, market_rules: BacktestMarket,
                     cfg: RiskConfig, *, settle_ms: int = 0) -> Intent | Diag:
    """A LIMIT entry intent, or the fixed code that says why there is none."""
    avail = _ms(view.now) + settle_ms
    if signal.symbol != market_rules.symbol or signal.decision_time_ms > avail or not view.history(signal.symbol):
        return Diag.INVALID_PROPOSAL
    if signal.expires_at_ms <= avail:
        return Diag.EXPIRED_SIGNAL
    fps = dict(signal.source_fingerprints)
    supporting = signal.indicator_evidence + signal.structure_evidence
    every = supporting + signal.contradicting_evidence
    if (not fps or not supporting or not signal.invalidation_conditions
            or any(e.available_at_ms > avail or e.source_timeframe.value not in fps for e in every)):
        return Diag.MISSING_PROVENANCE
    r = market_rules.rules
    entry, stop = floor_to_step(signal.entry_zone_high, r.tick_size), floor_to_step(signal.stop_loss, r.tick_size)
    target = floor_to_step(signal.take_profit_levels[0], r.tick_size) if signal.take_profit_levels else Decimal(0)
    if not (0 < stop < entry < target) or entry < signal.entry_zone_low:
        return Diag.INVALID_LEVELS
    try:
        qty = max_quantity(risk_budget_exact(portfolio.equity, cfg), entry, stop, cfg.taker_fee_rate,
                           cfg.slippage_bps, r.step_size)
    except ValueError:
        return Diag.INVALID_LEVELS
    # a close stop lets the risk budget buy more than one position may be: fit the limit instead of being refused
    # exact Fractions: the caller's Decimal context is never used
    cap = min(Fraction(cfg.max_order_notional_usdt),
              Fraction(portfolio.equity) * Fraction(cfg.max_position_notional_pct) / 100)
    steps = int(cap * Fraction(95, 100) / Fraction(entry) / Fraction(r.step_size))
    qty = min(qty, exact_decimal(steps * Fraction(r.step_size)))
    if qty <= 0:
        return Diag.ZERO_SIZE
    fee, slip = Fraction(cfg.taker_fee_rate), Fraction(cfg.slippage_bps) / 10_000
    q, e, s, t = Fraction(qty), Fraction(entry), Fraction(stop), Fraction(target)
    technical = "; ".join(x.explanation for x in supporting) or "none"
    volume = "; ".join(x.explanation for x in every if x.category.value == "volume") or "no volume evidence"
    trade_id = "bt-" + sha256_hex({"signal": signal.signal_id, "content": signal.content_fingerprint})[:40]
    try:
        proposal = TradeProposal(
            trade_id=trade_id, symbol=signal.symbol, market_type=MarketType.SPOT, direction=ProposalDirection.LONG,
            strategy_id=signal.strategy_id, strategy_version=signal.strategy_version, timeframe=signal.timeframe.value,
            market_regime=signal.market_regime, proposed_entry=entry, proposed_stop_loss=stop,
            proposed_take_profit=target, proposed_position_size=qty,
            estimated_risk=exact_decimal(q * (abs(e - s) + e * fee + s * fee + e * slip)),
            estimated_fees=exact_decimal(q * (e + s) * fee),
            expected_reward_to_risk=_ratio((t - e) / (e - s)), confidence_score=signal.confidence_score,
            supporting_evidence=[_evidence(signal, x, fps) for x in supporting],
            contradictory_evidence=[_evidence(signal, x, fps) for x in signal.contradicting_evidence],
            news_context="none: a backtest has no news input", technical_context=technical, volume_context=volume,
            invalidation_conditions=list(signal.invalidation_conditions),
            data_timestamps={"price": _at(avail)},
            agent_reports=[f"signal:{signal.signal_id}", f"signal_content:{signal.content_fingerprint}"])
        return Intent(proposal, _market(view, market_rules), OrderType.LIMIT, _at(signal.expires_at_ms))
    except (ValidationError, ValueError):
        return Diag.INVALID_PROPOSAL


def _ratio(f: Fraction) -> Decimal:
    """Informational reward/risk, rounded once (half-even, 8 places) in a private context."""
    from decimal import ROUND_HALF_EVEN, Context
    scaled = Context(prec=60, rounding=ROUND_HALF_EVEN, traps=[]).divide(Decimal(f.numerator), Decimal(f.denominator))
    return Context(prec=60, rounding=ROUND_HALF_EVEN, traps=[]).quantize(scaled, Decimal("1e-8"))


@dataclass
class StrategyDecider:
    """The thin `decide(view)` for run_backtest. It only reads the exchange (positions, orders, valuation)."""
    strategy: BaseStrategy
    config: StrategyConfig
    market: BacktestMarket
    exchange: PaperExchange
    cfg: RiskConfig
    settle_margin: timedelta = timedelta(0)
    venue: Exchange = Exchange.BINANCE
    diagnostics: list[Diagnostic] = field(default_factory=list)
    records: list[SignalRecord] = field(default_factory=list)
    _seen: set[str] = field(default_factory=set)
    # decisions the strategy could not make: (view time, names of the missing inputs)
    unready: list[tuple[datetime, tuple[str, ...]]] = field(default_factory=list)

    def _no(self, view: View, code: Diag, signal_id: str | None = None) -> list[Intent]:
        self.diagnostics.append(Diagnostic(view.now, code, signal_id))
        return []

    def __call__(self, view: View) -> list[Intent]:
        settle_ms = self.settle_margin // _MS
        try:
            context = view_to_context(view, self.market.symbol, self.config, settle_ms=settle_ms, venue=self.venue)
        except AdapterError as exc:
            if exc.code is Diag.CONTEXT_UNAVAILABLE:
                self.unready.append((view.now, (exc.code.value,)))
            return self._no(view, exc.code)
        result = self.strategy.evaluate(context, self.config)
        if isinstance(result, NoSignal):
            if NoSignalReason.WARMUP in result.reasons:  # indicator names, and/or "trend" for pivot structure
                missing = (o.name for o in context.indicators + context.trends if o.reason is not AlignReason.OK)
                self.unready.append((view.now, tuple(sorted(missing))))
            return self._no(view, Diag.NO_SIGNAL)
        sid = result.signal_id
        if sid in self._seen:
            return self._no(view, Diag.DUPLICATE_SIGNAL, sid)
        self._seen.add(sid)
        pos = self.exchange.positions.get(self.market.symbol)
        if pos is not None and pos.qty != 0:
            return self._no(view, Diag.POSITION_HELD, sid)
        if any(o.symbol == self.market.symbol and o.status in LIVE for o in self.exchange.orders.values()):
            return self._no(view, Diag.ORDER_PENDING, sid)
        marks = {b.symbol: b.close for b in view.last_batch}
        portfolio = self.exchange.portfolio_snapshot(marks, view.now + self.settle_margin)
        out = signal_to_intent(result, view, portfolio, self.market, self.cfg, settle_ms=settle_ms)
        if isinstance(out, Diag):
            return self._no(view, out, sid)
        self.records.append(SignalRecord(view.now, sid, result.content_fingerprint, out.proposal.trade_id,
                                         result.data_timestamps, result.source_fingerprints, result.expires_at_ms))
        return [out]


def make_decider(strategy: BaseStrategy, config: StrategyConfig, market: BacktestMarket, exchange: PaperExchange,
                 cfg: RiskConfig, *, settle_margin: timedelta = timedelta(0)) -> StrategyDecider:
    strategy.validate_config(config)
    return StrategyDecider(strategy, config, market, exchange, cfg, settle_margin)
