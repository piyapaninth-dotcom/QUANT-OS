"""Process settings (env) and risk limits (config/risk.toml)."""
import hashlib
import os
import tomllib
from decimal import Decimal
from enum import StrEnum
from pathlib import Path

from pydantic import BaseModel, ConfigDict, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

ROOT = Path(__file__).resolve().parents[2]
# Where the app writes its two small local files (deployment identity, clock note). Docker sets a volume here.
STATE_DIR = Path(os.environ.get("STATE_DIR") or ROOT)


class TradingMode(StrEnum):
    """Every mode is simulated. Live/testnet exchange execution does not exist (docs/DECISIONS.md D-002)."""
    DEV = "DEV"
    BACKTEST = "BACKTEST"
    PAPER = "PAPER"


# The risk engine rejects anything not in here, even if a caller bypasses the enum.
SIMULATED_MODES = frozenset(TradingMode)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    app_env: str = "dev"  # dev | test | prod
    trading_mode: TradingMode = TradingMode.PAPER
    database_url: str = f"sqlite:///{ROOT / 'tradeplat.db'}"
    risk_config_path: Path = ROOT / "config" / "risk.toml"
    paper_config_path: Path = ROOT / "config" / "paper.toml"
    operator_token: SecretStr | None = None
    log_level: str = "INFO"
    # AI research provider only (Milestone 8). No exchange trading credentials exist in this app.
    anthropic_api_key: SecretStr | None = None
    ai_provider: str = "fake"  # only the offline pretend provider exists so far


class RiskConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    max_risk_per_trade_pct: Decimal
    max_daily_loss_pct: Decimal
    max_weekly_loss_pct: Decimal
    max_drawdown_pct: Decimal
    max_position_notional_pct: Decimal
    max_total_exposure_pct: Decimal
    max_symbol_concentration_pct: Decimal
    max_correlated_exposure_pct: Decimal
    max_concurrent_positions: int
    max_order_notional_usdt: Decimal
    min_24h_quote_volume_usdt: Decimal
    max_spread_bps: Decimal
    taker_fee_rate: Decimal
    slippage_bps: Decimal
    correlation_groups: tuple[tuple[str, ...], ...]
    max_data_age_seconds: dict[str, int]
    sha256: str  # hash of the file bytes, stored with every risk decision

    @model_validator(mode="after")
    def _sane(self) -> RiskConfig:
        if "price" not in self.max_data_age_seconds or "default" not in self.max_data_age_seconds:
            raise ValueError("max_data_age_seconds needs 'price' and 'default'")
        return self


def load_risk_config(path: Path) -> RiskConfig:
    raw = path.read_bytes()
    return RiskConfig(**tomllib.loads(raw.decode()), sha256=hashlib.sha256(raw).hexdigest())
