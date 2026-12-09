"""SQLAlchemy models. SQLite in dev/test, Postgres in Docker; same models."""
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    Engine,
    Integer,
    MetaData,
    SmallInteger,
    String,
    UniqueConstraint,
    create_engine,
    false,
    select,
    text,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, sessionmaker

from tradeplat.core.config import ROOT
from tradeplat.db_types import ExactDecimal


def utcnow() -> datetime:
    return datetime.now(UTC)


def as_utc(value: datetime) -> datetime:
    """SQLite returns times without a timezone (they were stored as UTC); PostgreSQL returns the session's zone."""
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


class Base(DeclarativeBase):
    # Fixed constraint names, identical on SQLite and Postgres, so later migrations can refer to them by name.
    metadata = MetaData(naming_convention={
        "ix": "ix_%(column_0_label)s",
        "uq": "uq_%(table_name)s_%(column_0_name)s",
        "ck": "ck_%(table_name)s_%(constraint_name)s",
        "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
        "pk": "pk_%(table_name)s",
    })


class AuditLog(Base):
    __tablename__ = "audit_log"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
    actor: Mapped[str] = mapped_column(String(64))
    action: Mapped[str] = mapped_column(String(64), index=True)
    detail: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)


class RiskDecisionRecord(Base):
    __tablename__ = "risk_decisions"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    trade_id: Mapped[str] = mapped_column(String(64), index=True)
    approved: Mapped[bool] = mapped_column(Boolean)
    proposal: Mapped[dict[str, Any]] = mapped_column(JSON)
    decision: Mapped[dict[str, Any]] = mapped_column(JSON)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class SystemState(Base):
    """Single row (id=1). Kill switch lives here so every process sees the same value."""
    __tablename__ = "system_state"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    kill_switch: Mapped[bool] = mapped_column(Boolean, default=False)
    kill_switch_reason: Mapped[str | None] = mapped_column(String(500), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


# --- Market data (Milestone 2.1, migration 0002). Prices and quantities are ExactDecimal: see db_types.py. ---
# Exchange, symbol and timeframe are plain strings validated in code, so adding one needs no migration.

class MarketSymbolRow(Base):
    """One spot trading pair and its trading filters, as last reported by the exchange (mutable)."""
    __tablename__ = "market_symbols"
    exchange: Mapped[str] = mapped_column(String(16), primary_key=True)
    symbol: Mapped[str] = mapped_column(String(20), primary_key=True)
    base_asset: Mapped[str] = mapped_column(String(20))
    quote_asset: Mapped[str] = mapped_column(String(20))
    is_trading: Mapped[bool] = mapped_column(Boolean)
    tick_size: Mapped[Decimal] = mapped_column(ExactDecimal())
    step_size: Mapped[Decimal] = mapped_column(ExactDecimal())
    min_qty: Mapped[Decimal] = mapped_column(ExactDecimal())
    max_qty: Mapped[Decimal] = mapped_column(ExactDecimal())
    min_notional: Mapped[Decimal] = mapped_column(ExactDecimal())
    source: Mapped[str] = mapped_column(String(64))
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class CandleRow(Base):
    """One CLOSED candle. Never updated by the worker or API; only the audited correction command bumps `revision`."""
    __tablename__ = "candles"
    exchange: Mapped[str] = mapped_column(String(16), primary_key=True)
    symbol: Mapped[str] = mapped_column(String(20), primary_key=True)
    timeframe: Mapped[str] = mapped_column(String(3), primary_key=True)
    open_time_ms: Mapped[int] = mapped_column(BigInteger, primary_key=True)  # UTC milliseconds
    open: Mapped[Decimal] = mapped_column(ExactDecimal())
    high: Mapped[Decimal] = mapped_column(ExactDecimal())
    low: Mapped[Decimal] = mapped_column(ExactDecimal())
    close: Mapped[Decimal] = mapped_column(ExactDecimal())
    volume: Mapped[Decimal] = mapped_column(ExactDecimal())
    quote_volume: Mapped[Decimal | None] = mapped_column(ExactDecimal(), nullable=True)
    trade_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    provider_close_time_ms: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    source: Mapped[str] = mapped_column(String(64))
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    revision: Mapped[int] = mapped_column(SmallInteger, default=1)  # 1 = as first stored; +1 per audited correction
    __table_args__ = (
        CheckConstraint("open_time_ms >= 0", name="open_time_nonneg"),
        CheckConstraint("revision >= 1", name="revision_positive"),
    )


class TickerRow(Base):
    """Latest price snapshot per pair (overwritten each cycle)."""
    __tablename__ = "tickers"
    exchange: Mapped[str] = mapped_column(String(16), primary_key=True)
    symbol: Mapped[str] = mapped_column(String(20), primary_key=True)
    last_price: Mapped[Decimal] = mapped_column(ExactDecimal())
    bid: Mapped[Decimal | None] = mapped_column(ExactDecimal(), nullable=True)
    ask: Mapped[Decimal | None] = mapped_column(ExactDecimal(), nullable=True)
    volume_24h: Mapped[Decimal] = mapped_column(ExactDecimal())
    quote_volume_24h: Mapped[Decimal] = mapped_column(ExactDecimal())
    price_change_pct_24h: Mapped[Decimal | None] = mapped_column(ExactDecimal(), nullable=True)
    exchange_time_ms: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    source: Mapped[str] = mapped_column(String(64))
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class SyncStateRow(Base):
    """Where the worker is up to, per series, and how healthy it is."""
    __tablename__ = "sync_state"
    exchange: Mapped[str] = mapped_column(String(16), primary_key=True)
    symbol: Mapped[str] = mapped_column(String(20), primary_key=True)
    timeframe: Mapped[str] = mapped_column(String(3), primary_key=True)
    newest_open_time_ms: Mapped[int | None] = mapped_column(BigInteger, nullable=True)  # newest candle stored
    last_success_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    consecutive_failures: Mapped[int] = mapped_column(Integer, default=0)
    last_error: Mapped[str | None] = mapped_column(String(500), nullable=True)


class MarketDataIssue(Base):
    """Investigation record: a rejected candle, a conflict, a gap. Never deleted; resolution is recorded in place."""
    __tablename__ = "market_data_issues"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    exchange: Mapped[str] = mapped_column(String(16))
    symbol: Mapped[str] = mapped_column(String(20))
    timeframe: Mapped[str | None] = mapped_column(String(3), nullable=True)
    open_time_ms: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    kind: Mapped[str] = mapped_column(String(48))
    severity: Mapped[str] = mapped_column(String(8))  # INFO | WARNING | ERROR
    detail: Mapped[str] = mapped_column(String(500))
    stored_values: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)  # the stored candle, in full
    proposed_values: Mapped[list[dict[str, Any]] | None] = mapped_column(JSON, nullable=True)  # candidates, in order
    fingerprint: Mapped[str] = mapped_column(String(64))  # SHA-256 of what the issue is about: repeats count, not add
    occurrences: Mapped[int] = mapped_column(Integer, default=1)
    first_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(String(12), default="OPEN", index=True)  # OPEN | RESOLVED
    resolution: Mapped[str | None] = mapped_column(String(32), nullable=True)  # KEPT_STORED | REPLACED_WITH_PROPOSED
    resolution_reason: Mapped[str | None] = mapped_column(String(500), nullable=True)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    resolved_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    __table_args__ = (UniqueConstraint("fingerprint"),)


class WorkerLeaseRow(Base):
    """Who may write market data. One row, inserted by migration 0003; used only by market_data/lease.py (D-017)."""
    __tablename__ = "worker_lease"
    name: Mapped[str] = mapped_column(String(32), primary_key=True)
    holder_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    fencing_token: Mapped[int] = mapped_column(BigInteger)  # +1 per acquisition, never reused
    acquired_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    holder_label: Mapped[str | None] = mapped_column(String(64), nullable=True)  # diagnostics only
    __table_args__ = (
        CheckConstraint("fencing_token >= 0", name="token_nonneg"),
        CheckConstraint(
            "(holder_id IS NULL AND acquired_at IS NULL AND heartbeat_at IS NULL AND expires_at IS NULL) OR "
            "(holder_id IS NOT NULL AND acquired_at IS NOT NULL AND heartbeat_at IS NOT NULL "
            "AND expires_at IS NOT NULL)", name="held_or_free"),
    )


class ProviderStateRow(Base):
    """Persistent provider restrictions. One row per provider, inserted by migration 0004; never auto-created.

    Storage only (D-020 S5): nothing reads or writes it yet. The effective restriction is derived from these columns
    by market_data/provider_state.py at the database clock, never stored.
    """
    __tablename__ = "provider_state"
    provider: Mapped[str] = mapped_column(String(32), primary_key=True)
    manual_block: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    ban_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    cooldown_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    strikes: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    last_restriction_kind: Mapped[str | None] = mapped_column(String(16), nullable=True)  # history only
    last_http_status: Mapped[int | None] = mapped_column(SmallInteger, nullable=True)  # history only
    last_restriction_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    requested_wait_s: Mapped[int | None] = mapped_column(Integer, nullable=True)  # diagnostic only
    in_flight_holder: Mapped[str | None] = mapped_column(String(36), nullable=True)
    in_flight_epoch: Mapped[int] = mapped_column(BigInteger, default=0, server_default="0")  # +1 per acquisition
    in_flight_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    __table_args__ = (
        CheckConstraint("strikes >= 0", name="strikes_nonneg"),
        CheckConstraint("in_flight_epoch >= 0", name="epoch_nonneg"),
        CheckConstraint(
            "(in_flight_holder IS NULL AND in_flight_until IS NULL) OR "
            "(in_flight_holder IS NOT NULL AND in_flight_until IS NOT NULL)", name="marker_complete"),
        CheckConstraint(
            "(last_restriction_kind IS NULL AND last_http_status IS NULL AND last_restriction_at IS NULL) OR "
            "(last_restriction_kind IS NOT NULL AND last_http_status IS NOT NULL AND last_restriction_at IS NOT NULL "
            "AND ((last_restriction_kind = 'RATE_LIMIT' AND last_http_status = 429) OR "
            "(last_restriction_kind = 'BAN' AND last_http_status = 418) OR "
            "(last_restriction_kind = 'GEO' AND last_http_status = 451)))",
            name="last_restriction_valid"),
        CheckConstraint("requested_wait_s IS NULL OR requested_wait_s > 0", name="requested_wait_positive"),
    )


class ProviderStateAuditRow(Base):
    """One audited operator action on provider_state (D-020 S7, migration 0005). Written only by the clearance command,
    in the same transaction as the change it records."""
    __tablename__ = "provider_state_audit"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    provider: Mapped[str] = mapped_column(String(32))
    action: Mapped[str] = mapped_column(String(32))
    operator: Mapped[str] = mapped_column(String(64))
    reason: Mapped[str] = mapped_column(String(500))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))  # the DATABASE clock
    previous_manual_block: Mapped[bool] = mapped_column(Boolean)
    new_manual_block: Mapped[bool] = mapped_column(Boolean)
    __table_args__ = (
        CheckConstraint("action = 'CLEAR_MANUAL_BLOCK'", name="action_known"),
        CheckConstraint("length(trim(operator)) > 0", name="operator_set"),
        CheckConstraint("length(trim(reason)) > 0", name="reason_set"),
        CheckConstraint("previous_manual_block AND NOT new_manual_block", name="clears_a_block"),
    )


def alembic_config(url: str | None = None) -> Config:
    cfg = Config(str(ROOT / "alembic.ini"))
    if url:
        cfg.attributes["database_url"] = url
    return cfg


def check_schema_current(engine: Engine) -> None:
    """Refuse to run against a database whose schema is not at the latest migration (D-010: no silent migrating)."""
    head = ScriptDirectory.from_config(alembic_config()).get_current_head()
    with engine.connect() as c:
        current = MigrationContext.configure(c).get_current_revision()
    if current != head:
        raise RuntimeError(f"database schema is at revision {current}, code expects {head}: run `alembic upgrade head`")


def make_sessionmaker(url: str) -> sessionmaker[Session]:
    engine = create_engine(url, connect_args={"check_same_thread": False} if url.startswith("sqlite") else {})
    check_schema_current(engine)
    return sessionmaker(engine, expire_on_commit=False)


def get_state(s: Session) -> SystemState:
    st = s.get(SystemState, 1)
    if st is None:
        st = SystemState(id=1, kill_switch=False)
        s.add(st)
        s.flush()
    return st


def db_ok(s: Session) -> bool:
    try:
        s.execute(text("SELECT 1"))
        return True
    except Exception:
        return False


def audit(s: Session, actor: str, action: str, **detail: Any) -> None:
    s.add(AuditLog(actor=actor, action=action, detail=detail))


def recent_audit(s: Session, limit: int = 50) -> list[AuditLog]:
    return list(s.scalars(select(AuditLog).order_by(AuditLog.id.desc()).limit(limit)))
