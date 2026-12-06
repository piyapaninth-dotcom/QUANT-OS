"""Shared data contracts. Every agent output and trade proposal is one of these, validated."""
from datetime import datetime
from decimal import Decimal
from enum import StrEnum

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from tradeplat.core.config import TradingMode


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Direction(StrEnum):
    LONG = "LONG"
    SHORT = "SHORT"


class MarketType(StrEnum):
    # Only contract type the sizing math supports. Anything else fails validation.
    USDT_M_PERPETUAL = "USDT_M_PERPETUAL"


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


INTERVALS = {"1m", "3m", "5m", "15m", "30m", "1h", "2h", "4h", "6h", "8h", "12h", "1d", "3d", "1w"}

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
    leverage: int = Field(ge=1)
    estimated_risk: Decimal = Field(ge=0)
    estimated_fees: Decimal = Field(ge=0)
    estimated_funding: Decimal
    expected_reward_to_risk: Decimal = Positive
    confidence_score: float = Field(ge=0, le=1)
    supporting_evidence: list[Evidence] = Field(min_length=1)
    contradictory_evidence: list[Evidence]
    news_context: str
    technical_context: str
    volume_context: str
    derivatives_context: str
    invalidation_conditions: list[str] = Field(min_length=1)
    data_timestamps: dict[str, AwareDatetime]
    agent_reports: list[str]
    risk_validation_status: RiskStatus = RiskStatus.PENDING
    approval_status: ApprovalStatus = ApprovalStatus.PENDING

    @model_validator(mode="after")
    def _check(self) -> "TradeProposal":
        if self.timeframe not in INTERVALS:
            raise ValueError(f"unsupported timeframe {self.timeframe}")
        e, s, t = self.proposed_entry, self.proposed_stop_loss, self.proposed_take_profit
        if self.direction == Direction.LONG and not (s < e < t):
            raise ValueError("LONG needs stop < entry < take_profit")
        if self.direction == Direction.SHORT and not (t < e < s):
            raise ValueError("SHORT needs take_profit < entry < stop")
        return self


class Position(Strict):
    symbol: str
    direction: Direction
    notional: Decimal = Field(ge=0)  # absolute USDT notional at mark
    unrealized_pnl: Decimal = Decimal(0)


class PortfolioSnapshot(Strict):
    equity: Decimal = Positive
    available_margin: Decimal = Field(ge=0)
    peak_equity: Decimal = Positive
    realized_pnl_today: Decimal
    realized_pnl_week: Decimal
    positions: list[Position] = []
    seen_trade_ids: set[str] = set()  # proposals already submitted, for duplicate prevention


class SymbolRules(Strict):
    """From exchangeInfo filters (PRICE_FILTER, LOT_SIZE, MIN_NOTIONAL) + leverage bracket."""
    tick_size: Decimal = Positive
    step_size: Decimal = Positive
    min_qty: Decimal = Positive
    max_qty: Decimal = Positive
    min_notional: Decimal = Field(ge=0)
    maint_margin_rate: Decimal = Field(ge=0, lt=1)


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
    margin_required: Decimal
    liquidation_price: Decimal | None
    risk_config_sha256: str
    mode: TradingMode
    evaluated_at: datetime
