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
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    LargeBinary,
    MetaData,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    create_engine,
    false,
    func,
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


# ---------- signal persistence (M4.9c, migration 0006) ----------
# Research signals only: nothing here can place an order or touch a balance. The migration holds the same CHECK
# expressions (a test compares them) plus the append-only triggers, which cannot be expressed in the models.
SIGNAL_EVENT_KINDS = ("accepted", "revised", "invalidated", "expired", "suppressed_duplicate", "suppressed_cooldown")
SIGNAL_TIMEFRAMES = ("1m", "5m", "15m", "30m", "1h", "4h", "1d", "1w")


def _sql_list(values: tuple[str, ...]) -> str:
    return ", ".join(f"'{v}'" for v in values)


def _hash64(column: str) -> str:
    """Length and lower case only: a hex-only check has no portable spelling, so hex shape is verified by the codec."""
    return f"length({column}) = 64 AND {column} = lower({column})"


# Every CHECK below tests IS NOT NULL / IS NULL explicitly: a comparison with NULL is NULL, and a CHECK that
# evaluates to NULL PASSES, so "kind = 'x' AND col = 0" alone would accept a missing col.
_TERMINAL = "('invalidated', 'expired')"
_KINDS = _sql_list(SIGNAL_EVENT_KINDS)


class LifecyclePolicyRow(Base):
    """An immutable lifecycle policy snapshot. Replay never re-reads it: recorded events already hold the decisions."""
    __tablename__ = "lifecycle_policies"
    policy_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    version: Mapped[int] = mapped_column(Integer)
    cooldown_bars: Mapped[int] = mapped_column(Integer)
    max_active: Mapped[int] = mapped_column(Integer)
    canonical_text: Mapped[str] = mapped_column(String(500))
    policy_hash: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())  # audit only
    __table_args__ = (
        UniqueConstraint("version"),
        UniqueConstraint("policy_hash"),
        CheckConstraint("version >= 1", name="version_positive"),
        CheckConstraint("cooldown_bars >= 0", name="cooldown_nonneg"),
        CheckConstraint("max_active >= 1", name="max_active_positive"),
        CheckConstraint("length(canonical_text) > 0", name="text_set"),
        CheckConstraint(_hash64("policy_hash"), name="hash_shape"),
    )


class SignalStreamRow(Base):
    """One row per strategy/exchange/symbol/timeframe group: the lock target and sequence counter of that group's
    lifecycle log. The only mutable signal table; a trigger limits what may change (see migration 0006)."""
    __tablename__ = "signal_streams"
    stream_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    strategy_id: Mapped[str] = mapped_column(String(64))
    exchange: Mapped[str] = mapped_column(String(32))
    symbol: Mapped[str] = mapped_column(String(32))
    timeframe: Mapped[str] = mapped_column(String(8))
    next_sequence: Mapped[int] = mapped_column(BigInteger, server_default="0")
    policy_id: Mapped[int] = mapped_column(ForeignKey("lifecycle_policies.policy_id"))
    policy_change_count: Mapped[int] = mapped_column(BigInteger, server_default="0")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    __table_args__ = (
        UniqueConstraint("strategy_id", "exchange", "symbol", "timeframe", name="uq_signal_streams_group"),
        CheckConstraint("length(trim(strategy_id)) > 0", name="strategy_set"),
        CheckConstraint("length(trim(exchange)) > 0", name="exchange_set"),
        CheckConstraint("length(trim(symbol)) > 0", name="symbol_set"),
        CheckConstraint(f"timeframe IN ({_sql_list(SIGNAL_TIMEFRAMES)})", name="timeframe_known"),
        CheckConstraint("next_sequence >= 0", name="sequence_nonneg"),
        CheckConstraint("policy_change_count >= 0", name="policy_changes_nonneg"),
    )


class SignalRow(Base):
    """The immutable logical identity of one accepted signal (its content lives in signal_revisions)."""
    __tablename__ = "signals"
    signal_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    stream_id: Mapped[int] = mapped_column(ForeignKey("signal_streams.stream_id"))
    strategy_version: Mapped[str] = mapped_column(String(32))
    config_hash: Mapped[str] = mapped_column(String(64))
    logical_key: Mapped[str | None] = mapped_column(String(200), nullable=True)
    direction: Mapped[str] = mapped_column(String(8))
    decision_time_ms: Mapped[int] = mapped_column(BigInteger)  # of revision 0
    accepted_sequence: Mapped[int] = mapped_column(BigInteger)
    accepted_at_ms: Mapped[int] = mapped_column(BigInteger)
    original_expires_at_ms: Mapped[int] = mapped_column(BigInteger)
    policy_id: Mapped[int] = mapped_column(ForeignKey("lifecycle_policies.policy_id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    __table_args__ = (
        UniqueConstraint("stream_id", "accepted_sequence", name="uq_signals_acceptance"),
        Index("ix_signals_stream_accepted", "stream_id", "accepted_at_ms"),
        CheckConstraint(_hash64("signal_id"), name="id_shape"),
        CheckConstraint(_hash64("config_hash"), name="config_shape"),
        CheckConstraint("length(trim(strategy_version)) > 0", name="version_set"),
        CheckConstraint("logical_key IS NULL OR length(trim(logical_key)) > 0", name="logical_key_set"),
        CheckConstraint("direction = 'LONG'", name="direction_long"),
        CheckConstraint("accepted_sequence >= 0", name="sequence_nonneg"),
        CheckConstraint("decision_time_ms >= 0 AND accepted_at_ms >= decision_time_ms "
                        "AND original_expires_at_ms > accepted_at_ms", name="times_ordered"),
    )


class SignalRevisionRow(Base):
    """One immutable version of a signal: its complete canonical payload. Revision 0 is the accepted content."""
    __tablename__ = "signal_revisions"
    signal_id: Mapped[str] = mapped_column(ForeignKey("signals.signal_id"), primary_key=True)
    revision_no: Mapped[int] = mapped_column(Integer, primary_key=True)
    content_fingerprint: Mapped[str] = mapped_column(String(64))
    payload_schema: Mapped[str] = mapped_column(String(32))
    payload_text: Mapped[str] = mapped_column(Text)  # the exact canonical text, never JSONB (which reorders)
    payload_sha256: Mapped[str] = mapped_column(String(64))
    decision_time_ms: Mapped[int] = mapped_column(BigInteger)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    __table_args__ = (
        CheckConstraint("revision_no >= 0", name="revision_nonneg"),
        CheckConstraint(_hash64("content_fingerprint"), name="fingerprint_shape"),
        CheckConstraint(_hash64("payload_sha256"), name="sha_shape"),
        CheckConstraint("payload_schema = 'signal-payload-v1'", name="schema_known"),
        CheckConstraint("length(payload_text) > 0 AND length(payload_text) <= 1048576", name="payload_size"),
        CheckConstraint("decision_time_ms >= 0", name="decision_nonneg"),
    )


class SignalLifecycleEventRow(Base):
    """One immutable lifecycle event. `known_signal_id` is the FK to an existing signal; it is NULL only for a
    SUPPRESSED_COOLDOWN of a signal that was never accepted (no signals row exists for it), and `signal_id` is then
    the id that was suppressed. Event times are explicit and trusted; `recorded_at` is the database clock, audit only.
    """
    __tablename__ = "signal_lifecycle_events"
    stream_id: Mapped[int] = mapped_column(ForeignKey("signal_streams.stream_id"), primary_key=True)
    sequence: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    operation_key: Mapped[str] = mapped_column(String(64))
    kind: Mapped[str] = mapped_column(String(24))
    signal_id: Mapped[str] = mapped_column(String(64))
    known_signal_id: Mapped[str | None] = mapped_column(ForeignKey("signals.signal_id"), nullable=True)
    revision_no: Mapped[int | None] = mapped_column(Integer, nullable=True)
    event_time_ms: Mapped[int] = mapped_column(BigInteger)
    content_fingerprint: Mapped[str | None] = mapped_column(String(64), nullable=True)
    expires_at_ms: Mapped[int | None] = mapped_column(BigInteger, nullable=True)  # the ORIGINAL expiry
    evidence_available_at_ms: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    detail: Mapped[str] = mapped_column(String(500), server_default="")
    policy_id: Mapped[int | None] = mapped_column(ForeignKey("lifecycle_policies.policy_id"), nullable=True)
    terminal: Mapped[int | None] = mapped_column(SmallInteger, nullable=True)  # 1 on INVALIDATED / EXPIRED, else NULL
    recorded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    __table_args__ = (
        ForeignKeyConstraint(["signal_id", "revision_no"],
                             ["signal_revisions.signal_id", "signal_revisions.revision_no"]),
        UniqueConstraint("operation_key"),
        UniqueConstraint("signal_id", "revision_no", name="uq_signal_lifecycle_events_signal_revision"),
        UniqueConstraint("signal_id", "terminal", name="uq_signal_lifecycle_events_signal_terminal"),
        Index("ix_signal_lifecycle_events_stream_time", "stream_id", "event_time_ms"),
        Index("ix_signal_lifecycle_events_signal", "signal_id", "sequence"),
        CheckConstraint("sequence >= 0", name="sequence_nonneg"),
        CheckConstraint("event_time_ms >= 0", name="time_nonneg"),
        CheckConstraint(_hash64("operation_key"), name="operation_key_shape"),
        CheckConstraint(f"kind IN ({_KINDS})", name="kind_known"),
        CheckConstraint(_hash64("signal_id"), name="signal_id_shape"),
        CheckConstraint(
            "(kind = 'accepted' AND revision_no IS NOT NULL AND revision_no = 0) OR "
            "(kind = 'revised' AND revision_no IS NOT NULL AND revision_no >= 1) OR "
            "(kind NOT IN ('accepted', 'revised') AND revision_no IS NULL)", name="revision_matches_kind"),
        CheckConstraint(
            "(kind = 'suppressed_cooldown' AND known_signal_id IS NULL) OR "
            "(kind <> 'suppressed_cooldown' AND known_signal_id IS NOT NULL AND known_signal_id = signal_id)",
            name="known_signal_matches_kind"),
        CheckConstraint(
            f"(kind IN {_TERMINAL} AND terminal IS NOT NULL AND terminal = 1) OR "
            f"(kind NOT IN {_TERMINAL} AND terminal IS NULL)", name="terminal_matches_kind"),
        CheckConstraint(
            "(kind = 'invalidated' AND evidence_available_at_ms IS NOT NULL AND evidence_available_at_ms >= 0 "
            "AND evidence_available_at_ms <= event_time_ms) OR "
            "(kind <> 'invalidated' AND evidence_available_at_ms IS NULL)", name="evidence_matches_kind"),
        CheckConstraint(
            "(kind IN ('accepted', 'revised') AND content_fingerprint IS NOT NULL "
            "AND length(content_fingerprint) = 64) OR (kind NOT IN ('accepted', 'revised') AND "
            "(content_fingerprint IS NULL OR length(content_fingerprint) = 64))", name="fingerprint_shape"),
        CheckConstraint(
            "(kind IN ('accepted', 'revised') AND expires_at_ms IS NOT NULL AND expires_at_ms > event_time_ms) OR "
            "(kind NOT IN ('accepted', 'revised') AND (expires_at_ms IS NULL OR expires_at_ms > 0))",
            name="expiry_matches_kind"),
        CheckConstraint(
            "(kind IN ('accepted', 'suppressed_cooldown') AND policy_id IS NOT NULL) OR "
            "(kind NOT IN ('accepted', 'suppressed_cooldown') AND policy_id IS NULL)", name="policy_matches_kind"),
        CheckConstraint("length(detail) <= 500", name="detail_length"),
    )


class SignalPolicyChangeRow(Base):
    """Durable record of one stream policy change. `change_id` is caller-supplied and unique, so a retry of the same
    change is recognised. The migration's triggers tie the stream update to exactly one of these rows."""
    __tablename__ = "signal_policy_changes"
    change_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    stream_id: Mapped[int] = mapped_column(ForeignKey("signal_streams.stream_id"))
    change_no: Mapped[int] = mapped_column(BigInteger)
    previous_policy_id: Mapped[int] = mapped_column(ForeignKey("lifecycle_policies.policy_id"))
    new_policy_id: Mapped[int] = mapped_column(ForeignKey("lifecycle_policies.policy_id"))
    actor: Mapped[str] = mapped_column(String(64))
    reason: Mapped[str] = mapped_column(String(500))
    changed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())  # DB clock
    __table_args__ = (
        UniqueConstraint("stream_id", "change_no", name="uq_signal_policy_changes_number"),
        CheckConstraint("length(trim(change_id)) > 0", name="change_id_set"),
        CheckConstraint("change_no >= 1", name="change_no_positive"),
        CheckConstraint("previous_policy_id <> new_policy_id", name="policies_differ"),
        CheckConstraint("length(trim(actor)) > 0", name="actor_set"),
        CheckConstraint("length(trim(reason)) > 0", name="reason_set"),
    )


# ---------- network authorization (M2-C8d-1, migration 0007) ----------
# Storage only: nothing reads or writes these tables yet and they grant nothing. All four are append-only (triggers in
# the migration). The capability ids are repeated here on purpose: a test checks them against the pure capability
# contract, which no production module imports yet. The migration also holds PostgreSQL-only rules no model can express.
NETWORK_CAPABILITIES = ("binance_rest_public", "coingecko_rest_metadata", "binance_ws_notify")


class NetworkDeploymentRow(Base):
    """One deployment identity generation. A rotation is a NEW row; the migration inserts none."""
    __tablename__ = "network_deployment"
    generation: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    deployment_id: Mapped[str] = mapped_column(String(36))
    provisioned_by: Mapped[str] = mapped_column(String(64))
    reason: Mapped[str] = mapped_column(String(500))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))  # the DATABASE clock, supplied by the writer
    __table_args__ = (
        UniqueConstraint("deployment_id", name="uq_network_deployment_deployment_id"),
        CheckConstraint("generation >= 1", name="generation_positive"),
        CheckConstraint("length(deployment_id) = 36 AND deployment_id = lower(deployment_id)",
                        name="deployment_id_shape"),
        CheckConstraint("length(trim(provisioned_by)) > 0", name="provisioned_by_set"),
        CheckConstraint("length(trim(reason)) > 0", name="reason_set"),
    )


class NetworkPolicySnapshotRow(Base):
    """The exact canonical bytes of one capability policy, keyed by their SHA-256 (never reserialized)."""
    __tablename__ = "network_policy_snapshot"
    policy_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    capability: Mapped[str] = mapped_column(String(32))
    canonical_policy: Mapped[bytes] = mapped_column(LargeBinary)
    max_lifetime_s: Mapped[int] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    __table_args__ = (
        CheckConstraint(_hash64("policy_hash"), name="hash_shape"),
        CheckConstraint(f"capability IN ({_sql_list(NETWORK_CAPABILITIES)})", name="capability_known"),
        CheckConstraint("length(canonical_policy) >= 1 AND length(canonical_policy) <= 4096", name="policy_size"),
        CheckConstraint("max_lifetime_s >= 1", name="lifetime_positive"),
    )


class NetworkAuthorizationRow(Base):
    """One immutable authorization epoch for one capability. Revocation is a separate event row, never an update."""
    __tablename__ = "network_authorization"
    capability: Mapped[str] = mapped_column(String(32), primary_key=True)
    epoch: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    policy_hash: Mapped[str] = mapped_column(ForeignKey("network_policy_snapshot.policy_hash"), type_=String(64))
    deployment_id: Mapped[str] = mapped_column(ForeignKey("network_deployment.deployment_id"), type_=String(36))
    not_before: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    lifetime_s: Mapped[int] = mapped_column(Integer)
    operator: Mapped[str] = mapped_column(String(64))
    reason: Mapped[str] = mapped_column(String(500))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    __table_args__ = (
        CheckConstraint(f"capability IN ({_sql_list(NETWORK_CAPABILITIES)})", name="capability_known"),
        CheckConstraint("epoch >= 1", name="epoch_positive"),
        CheckConstraint("lifetime_s >= 1", name="lifetime_positive"),
        CheckConstraint("expires_at > not_before", name="window_ordered"),
        CheckConstraint("length(trim(operator)) > 0", name="operator_set"),
        CheckConstraint("length(trim(reason)) > 0", name="reason_set"),
    )


class NetworkAuthorizationEventRow(Base):
    """An append-only revocation of one exact epoch. No status column: revocation is derived from these rows."""
    __tablename__ = "network_authorization_event"
    id: Mapped[int] = mapped_column(BigInteger().with_variant(Integer(), "sqlite"), primary_key=True,
                                    autoincrement=True)
    capability: Mapped[str] = mapped_column(String(32))
    epoch: Mapped[int] = mapped_column(BigInteger)
    action: Mapped[str] = mapped_column(String(16))
    operator: Mapped[str] = mapped_column(String(64))
    reason: Mapped[str] = mapped_column(String(500))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    __table_args__ = (
        ForeignKeyConstraint(["capability", "epoch"],
                             ["network_authorization.capability", "network_authorization.epoch"],
                             name="fk_network_authorization_event_capability_network_authorization"),
        UniqueConstraint("capability", "epoch", "action", name="uq_network_authorization_event_once"),
        CheckConstraint("action = 'REVOKE'", name="action_known"),
        CheckConstraint("length(trim(operator)) > 0", name="operator_set"),
        CheckConstraint("length(trim(reason)) > 0", name="reason_set"),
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


# ---- paper exchange journal (M5-G4-C-J5; revision 0008). Not yet run on PostgreSQL. ----
class PaperJournalHeadRow(Base):
    """The single mutable row: the compare-and-set target of the one writer (head sequence, head hash, writer epoch)."""
    __tablename__ = "paper_journal_head"
    journal_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    genesis_hash: Mapped[str] = mapped_column(String(64))
    head_seq: Mapped[int] = mapped_column(BigInteger, server_default="0")
    head_hash: Mapped[str] = mapped_column(String(64))
    writer_epoch: Mapped[int] = mapped_column(BigInteger, server_default="0")
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    __table_args__ = (
        CheckConstraint("length(genesis_hash) = 64 AND genesis_hash = lower(genesis_hash)", name="genesis_shape"),
        CheckConstraint("length(head_hash) = 64 AND head_hash = lower(head_hash)", name="head_shape"),
        CheckConstraint("head_seq >= 0", name="seq_nonneg"),
        CheckConstraint("writer_epoch >= 0", name="epoch_nonneg"),
    )


class PaperJournalEntryRow(Base):
    """One committed unit: gapless sequence, hash chain, unique (unit_type, unit_key). Append-only by convention here;
    database triggers are NOT part of 0008 (the chain verification is the tamper evidence)."""
    __tablename__ = "paper_journal_entries"
    seq: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    prev_hash: Mapped[str] = mapped_column(String(64))
    entry_hash: Mapped[str] = mapped_column(String(64))
    writer_epoch: Mapped[int] = mapped_column(BigInteger)
    unit_type: Mapped[str] = mapped_column(String(32))
    unit_key: Mapped[str] = mapped_column(String(200))
    committed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    __table_args__ = (
        UniqueConstraint("unit_type", "unit_key", name="uq_paper_journal_entries_unit"),
        UniqueConstraint("entry_hash", name="uq_paper_journal_entries_entry_hash"),
        CheckConstraint("seq >= 1", name="seq_positive"),
        CheckConstraint("length(prev_hash) = 64 AND prev_hash = lower(prev_hash)", name="prev_shape"),
        CheckConstraint("length(entry_hash) = 64 AND entry_hash = lower(entry_hash)", name="entry_shape"),
        CheckConstraint("writer_epoch >= 0", name="epoch_nonneg"),
        CheckConstraint("length(trim(unit_type)) > 0 AND length(trim(unit_key)) > 0", name="unit_set"),
    )


class PaperJournalEvidenceRow(Base):
    """One evidence record of a unit at a fixed position. (stream, ident) is unique across the whole journal;
    order_id/ordinal are set for order events only, so one order never has two events with the same ordinal."""
    __tablename__ = "paper_journal_evidence"
    seq: Mapped[int] = mapped_column(ForeignKey("paper_journal_entries.seq"), primary_key=True)
    pos: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    stream: Mapped[str] = mapped_column(String(32))
    ident: Mapped[str] = mapped_column(String(200))
    fingerprint: Mapped[str] = mapped_column(String(64))
    record: Mapped[Any] = mapped_column(JSON)
    order_id: Mapped[str | None] = mapped_column(String(200), nullable=True)
    ordinal: Mapped[int | None] = mapped_column(Integer, nullable=True)
    __table_args__ = (
        UniqueConstraint("stream", "ident", name="uq_paper_journal_evidence_identity"),
        UniqueConstraint("order_id", "ordinal", name="uq_paper_journal_evidence_order_ordinal"),
        CheckConstraint("pos >= 0", name="pos_nonneg"),
        CheckConstraint("length(trim(stream)) > 0 AND length(trim(ident)) > 0", name="identity_set"),
        CheckConstraint("length(fingerprint) = 64 AND fingerprint = lower(fingerprint)", name="fingerprint_shape"),
        CheckConstraint("(order_id IS NULL AND ordinal IS NULL) OR (order_id IS NOT NULL AND ordinal IS NOT NULL "
                        "AND ordinal >= 0)", name="order_pair"),
    )


class PaperJournalConflictRow(Base):
    """A refused write. Outside the chain: it can never change the committed history."""
    __tablename__ = "paper_journal_conflicts"
    conflict_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    code: Mapped[str] = mapped_column(String(32))
    unit_type: Mapped[str] = mapped_column(String(32))
    unit_key: Mapped[str] = mapped_column(String(200))
    writer_epoch: Mapped[int] = mapped_column(BigInteger)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    __table_args__ = (CheckConstraint("length(trim(code)) > 0", name="code_set"),)
