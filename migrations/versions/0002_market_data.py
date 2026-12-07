"""Market data: candles, market_symbols, tickers, sync_state, market_data_issues (Milestone 2.1).

Revision ID: 0002
Revises: 0001
Created: 2026-12-07. Written by hand, then checked against tradeplat/db.py with `alembic check` (D-010).

Exact decimals: PostgreSQL NUMERIC(38,18); SQLite VARCHAR(40) (text affinity, so SQLite never turns the text into a
float). This is a frozen copy of what tradeplat.db_types.ExactDecimal declares, on purpose: later changes to that
class must not silently change what this migration does. `worker_lease` belongs to a later migration (0003).
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0002"
down_revision: str | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

EXACT = sa.Numeric(38, 18).with_variant(sa.String(40), "sqlite")


def upgrade() -> None:
    op.create_table(
        "market_symbols",
        sa.Column("exchange", sa.String(length=16), nullable=False),
        sa.Column("symbol", sa.String(length=20), nullable=False),
        sa.Column("base_asset", sa.String(length=20), nullable=False),
        sa.Column("quote_asset", sa.String(length=20), nullable=False),
        sa.Column("is_trading", sa.Boolean(), nullable=False),
        sa.Column("tick_size", EXACT, nullable=False),
        sa.Column("step_size", EXACT, nullable=False),
        sa.Column("min_qty", EXACT, nullable=False),
        sa.Column("max_qty", EXACT, nullable=False),
        sa.Column("min_notional", EXACT, nullable=False),
        sa.Column("source", sa.String(length=64), nullable=False),
        sa.Column("fetched_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("exchange", "symbol", name=op.f("pk_market_symbols")),
    )
    op.create_table(
        "candles",
        sa.Column("exchange", sa.String(length=16), nullable=False),
        sa.Column("symbol", sa.String(length=20), nullable=False),
        sa.Column("timeframe", sa.String(length=3), nullable=False),
        sa.Column("open_time_ms", sa.BigInteger(), nullable=False),
        sa.Column("open", EXACT, nullable=False),
        sa.Column("high", EXACT, nullable=False),
        sa.Column("low", EXACT, nullable=False),
        sa.Column("close", EXACT, nullable=False),
        sa.Column("volume", EXACT, nullable=False),
        sa.Column("quote_volume", EXACT, nullable=True),
        sa.Column("trade_count", sa.Integer(), nullable=True),
        sa.Column("provider_close_time_ms", sa.BigInteger(), nullable=True),
        sa.Column("source", sa.String(length=64), nullable=False),
        sa.Column("fetched_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revision", sa.SmallInteger(), nullable=False),
        sa.PrimaryKeyConstraint("exchange", "symbol", "timeframe", "open_time_ms", name=op.f("pk_candles")),
        sa.CheckConstraint("open_time_ms >= 0", name=op.f("ck_candles_open_time_nonneg")),
        sa.CheckConstraint("revision >= 1", name=op.f("ck_candles_revision_positive")),
    )
    op.create_table(
        "tickers",
        sa.Column("exchange", sa.String(length=16), nullable=False),
        sa.Column("symbol", sa.String(length=20), nullable=False),
        sa.Column("last_price", EXACT, nullable=False),
        sa.Column("bid", EXACT, nullable=True),
        sa.Column("ask", EXACT, nullable=True),
        sa.Column("volume_24h", EXACT, nullable=False),
        sa.Column("quote_volume_24h", EXACT, nullable=False),
        sa.Column("price_change_pct_24h", EXACT, nullable=True),
        sa.Column("exchange_time_ms", sa.BigInteger(), nullable=True),
        sa.Column("source", sa.String(length=64), nullable=False),
        sa.Column("fetched_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("exchange", "symbol", name=op.f("pk_tickers")),
    )
    op.create_table(
        "sync_state",
        sa.Column("exchange", sa.String(length=16), nullable=False),
        sa.Column("symbol", sa.String(length=20), nullable=False),
        sa.Column("timeframe", sa.String(length=3), nullable=False),
        sa.Column("newest_open_time_ms", sa.BigInteger(), nullable=True),
        sa.Column("last_success_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_attempt_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("consecutive_failures", sa.Integer(), nullable=False),
        sa.Column("last_error", sa.String(length=500), nullable=True),
        sa.PrimaryKeyConstraint("exchange", "symbol", "timeframe", name=op.f("pk_sync_state")),
    )
    op.create_table(
        "market_data_issues",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("exchange", sa.String(length=16), nullable=False),
        sa.Column("symbol", sa.String(length=20), nullable=False),
        sa.Column("timeframe", sa.String(length=3), nullable=True),
        sa.Column("open_time_ms", sa.BigInteger(), nullable=True),
        sa.Column("kind", sa.String(length=48), nullable=False),
        sa.Column("severity", sa.String(length=8), nullable=False),
        sa.Column("detail", sa.String(length=500), nullable=False),
        sa.Column("stored_values", sa.JSON(), nullable=True),
        sa.Column("proposed_values", sa.JSON(), nullable=True),
        sa.Column("fingerprint", sa.String(length=64), nullable=False),
        sa.Column("occurrences", sa.Integer(), nullable=False),
        sa.Column("first_seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("status", sa.String(length=12), nullable=False),
        sa.Column("resolution", sa.String(length=32), nullable=True),
        sa.Column("resolution_reason", sa.String(length=500), nullable=True),
        sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("resolved_by", sa.String(length=64), nullable=True),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_market_data_issues")),
        sa.UniqueConstraint("fingerprint", name=op.f("uq_market_data_issues_fingerprint")),
    )
    op.create_index(op.f("ix_market_data_issues_status"), "market_data_issues", ["status"], unique=False)


def downgrade() -> None:
    # Drops the market data and every investigation record. Development and tests only.
    op.drop_index(op.f("ix_market_data_issues_status"), table_name="market_data_issues")
    op.drop_table("market_data_issues")
    op.drop_table("sync_state")
    op.drop_table("tickers")
    op.drop_table("candles")
    op.drop_table("market_symbols")
