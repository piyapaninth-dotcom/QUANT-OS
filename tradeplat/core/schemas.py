"""Shared data contracts. Every agent output and trade proposal is one of these, validated."""
from datetime import datetime
from decimal import Decimal
from enum import StrEnum

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from tradeplat.core.config import TradingMode
from tradeplat.core.timeframes import Timeframe


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Direction(StrEnum):
    # Analysis vocabulary. Trades are LONG only in v1 (no short selling, D-011).
    LONG = "LONG"
    SHORT = "SHORT"


class MarketType(StrEnum):
    # v1 is spot only (D-011). Anything else, including perpetual futures, fails validation.
    SPOT = "SPOT"


class Regime(StrEnum):
    STRONG_UPTREND = "STRONG_UPTREND"
    WEAK_UPTREND = "WEAK_UPTREND"
    STRONG_DOWNTREND = "STRONG_DOWNTREND"
    WEAK_DOWNTREND = "WEAK_DOWNTREND"
    SIDEWAYS = "SIDEWAYS"
    HIGH_VOLATILITY = "HIGH_VOLATILITY"
    LOW_VOLATILITY = "LOW_VOLATILITY"
    VOLATILITY_EXPANSION = "VOLATILITY_EXPANSION"
    UNSTABLE = "UNSTABLE"
    UNKNOWN = "UNKNOWN"


class RiskStatus(StrEnum):
    PENDING = "PENDING"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"


class ApprovalStatus(StrEnum):
    NOT_REQUIRED = "NOT_REQUIRED"
    PENDING = "PENDING"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"
    EXPIRED = "EXPIRED"


# Derived from the Timeframe enum so the two can never drift apart (D-014). Exactly the 8 timeframes we store data for.
INTERVALS = frozenset(t.value for t in Timeframe)

Positive = Field(gt=0)


class Evidence(Strict):
    claim: str = Field(min_length=1)
    source_id: str = Field(min_length=1)  # same underlying source => same id, so it counts once
    url: str | None = None
    observed_at: AwareDatetime


class AgentReport(Strict):
    report_id: str
    agent: str
    agent_version: str
    generated_at: AwareDatetime
    symbol: str | None = None
    conclusion: str = Field(pattern="^(bullish|bearish|neutral|abstain)$")
    confidence: float = Field(ge=0, le=1)
    evidence: list[Evidence] = []
    data_timestamps: dict[str, AwareDatetime] = {}
    errors: list[str] = []


class TradeProposal(Strict):
    trade_id: str = Field(min_length=8)
    symbol: str = Field(pattern=r"^[A-Z0-9]{2,20}USDT$")
    market_type: MarketType
    direction: Direction
    strategy_id: str = Field(min_length=1)
    strategy_version: str = Field(min_length=1)
    timeframe: str
    market_regime: Regime
    proposed_entry: Decimal = Positive
    proposed_stop_loss: Decimal = Positive
    proposed_take_profit: Decimal = Positive
    proposed_position_size: Decimal = Positive
    estimated_risk: Decimal = Field(ge=0)
    estimated_fees: Decimal = Field(ge=0)
    expected_reward_to_risk: Decimal = Positive
    confidence_score: float = Field(ge=0, le=1)
    supporting_evidence: list[Evidence] = Field(min_length=1)
    contradictory_evidence: list[Evidence]
    news_context: str
    technical_context: str
    volume_context: str
    invalidation_conditions: list[str] = Field(min_length=1)
    data_timestamps: dict[str, AwareDatetime]
    agent_reports: list[str]
    risk_validation_status: RiskStatus = RiskStatus.PENDING
    approval_status: ApprovalStatus = ApprovalStatus.PENDING

    @model_validator(mode="after")
    def _check(self) -> TradeProposal:
        if self.timeframe not in INTERVALS:
            raise ValueError(f"unsupported timeframe {self.timeframe}")
        if self.direction != Direction.LONG:
            raise ValueError("spot v1 is long-only: short selling is not supported")
        e, s, t = self.proposed_entry, self.proposed_stop_loss, self.proposed_take_profit
        if not (s < e < t):
            raise ValueError("LONG needs stop < entry < take_profit")
        return self


class Position(Strict):
    """A spot holding (always long in v1)."""
    symbol: str
    notional: Decimal = Field(ge=0)  # USDT value at current price
    unrealized_pnl: Decimal = Decimal(0)


class PortfolioSnapshot(Strict):
    equity: Decimal = Positive
    available_cash: Decimal = Field(ge=0)  # free quote currency (USDT) for new spot buys
    peak_equity: Decimal = Positive
    realized_pnl_today: Decimal
    realized_pnl_week: Decimal
    positions: list[Position] = []
    seen_trade_ids: set[str] = set()  # proposals already submitted, for duplicate prevention


class SymbolRules(Strict):
    """Spot symbol filters from the exchange (PRICE_FILTER, LOT_SIZE, NOTIONAL/MIN_NOTIONAL)."""
    tick_size: Decimal = Positive
    step_size: Decimal = Positive
    min_qty: Decimal = Positive
    max_qty: Decimal = Positive
    min_notional: Decimal = Field(ge=0)


class MarketSnapshot(Strict):
    symbol: str
    bid: Decimal = Positive
    ask: Decimal = Positive
    quote_volume_24h: Decimal = Field(ge=0)
    rules: SymbolRules


class RiskDecision(Strict):
    trade_id: str
    approved: bool
    violations: list[str]
    max_quantity: Decimal
    notional: Decimal
    estimated_loss_at_stop: Decimal
    cash_required: Decimal  # notional + entry fee + entry slippage
    risk_config_sha256: str
    mode: TradingMode
    evaluated_at: datetime
