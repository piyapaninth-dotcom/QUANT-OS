"""Process settings (env) and risk limits (config/risk.toml)."""
import hashlib
import tomllib
from decimal import Decimal
from enum import StrEnum
from pathlib import Path

from pydantic import BaseModel, ConfigDict, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

ROOT = Path(__file__).resolve().parents[2]


class TradingMode(StrEnum):
    DEV = "DEV"
    BACKTEST = "BACKTEST"
    TESTNET = "TESTNET"
    PAPER = "PAPER"
    SHADOW = "SHADOW"
    LIVE = "LIVE"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    app_env: str = "dev"  # dev | test | prod
    trading_mode: TradingMode = TradingMode.PAPER
    live_trading_enabled: bool = False
    database_url: str = f"sqlite:///{ROOT / 'tradeplat.db'}"
    risk_config_path: Path = ROOT / "config" / "risk.toml"
    operator_token: SecretStr | None = None
    log_level: str = "INFO"

    binance_testnet_api_key: SecretStr | None = None
    binance_testnet_api_secret: SecretStr | None = None
    binance_live_api_key: SecretStr | None = None
    binance_live_api_secret: SecretStr | None = None
    anthropic_api_key: SecretStr | None = None

    @model_validator(mode="after")
    def _guard(self):
        if self.app_env == "test" and (self.binance_live_api_key or self.binance_live_api_secret):
            raise ValueError("APP_ENV=test must not have live Binance credentials")
        if self.trading_mode == TradingMode.LIVE and not self.live_trading_enabled:
            raise ValueError("TRADING_MODE=LIVE requires LIVE_TRADING_ENABLED=true")
        return self


class RiskConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    live_trading_enabled: bool
    max_risk_per_trade_pct: Decimal
    max_daily_loss_pct: Decimal
    max_weekly_loss_pct: Decimal
    max_drawdown_pct: Decimal
    max_leverage: int
    max_position_notional_pct: Decimal
    max_total_exposure_pct: Decimal
    max_symbol_concentration_pct: Decimal
    max_correlated_exposure_pct: Decimal
    max_concurrent_positions: int
    max_order_notional_usdt: Decimal
    min_24h_quote_volume_usdt: Decimal
    max_spread_bps: Decimal
    min_liquidation_buffer: Decimal
    taker_fee_rate: Decimal
    slippage_bps: Decimal
    correlation_groups: tuple[tuple[str, ...], ...]
    max_data_age_seconds: dict[str, int]
    sha256: str  # hash of the file bytes, stored with every risk decision

    @model_validator(mode="after")
    def _sane(self):
        if "price" not in self.max_data_age_seconds or "default" not in self.max_data_age_seconds:
            raise ValueError("max_data_age_seconds needs 'price' and 'default'")
        if self.max_leverage < 1:
            raise ValueError("max_leverage must be >= 1")
        return self


def load_risk_config(path: Path) -> RiskConfig:
    raw = path.read_bytes()
    return RiskConfig(**tomllib.loads(raw.decode()), sha256=hashlib.sha256(raw).hexdigest())
