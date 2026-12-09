"""Persistent provider restrictions: provider_state, with its one row (Milestone 2.3, D-020 S5).

Revision ID: 0004
Revises: 0003
Created: 2026-12-09. Written by hand, then checked against tradeplat/db.py with `alembic check` (D-010).

Storage only: nothing in the application reads or writes this table yet (the PostgreSQL gate is S6). The row is
inserted here and the application never creates it: a missing row means "refuse", so a deleted row can never be
mistaken for "no restriction".
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0004"
down_revision: str | None = "0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "provider_state",
        sa.Column("provider", sa.String(length=32), nullable=False),
        sa.Column("manual_block", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column("ban_until", sa.DateTime(timezone=True), nullable=True),
        sa.Column("cooldown_until", sa.DateTime(timezone=True), nullable=True),
        sa.Column("strikes", sa.Integer(), server_default="0", nullable=False),
        sa.Column("last_restriction_kind", sa.String(length=16), nullable=True),
        sa.Column("last_http_status", sa.SmallInteger(), nullable=True),
        sa.Column("last_restriction_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("requested_wait_s", sa.Integer(), nullable=True),
        sa.Column("in_flight_holder", sa.String(length=36), nullable=True),
        sa.Column("in_flight_epoch", sa.BigInteger(), server_default="0", nullable=False),
        sa.Column("in_flight_until", sa.DateTime(timezone=True), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("provider", name=op.f("pk_provider_state")),
        sa.CheckConstraint("strikes >= 0", name=op.f("ck_provider_state_strikes_nonneg")),
        sa.CheckConstraint("in_flight_epoch >= 0", name=op.f("ck_provider_state_epoch_nonneg")),
        sa.CheckConstraint(
            "(in_flight_holder IS NULL AND in_flight_until IS NULL) OR "
            "(in_flight_holder IS NOT NULL AND in_flight_until IS NOT NULL)",
            name=op.f("ck_provider_state_marker_complete")),
        # Every branch tests IS [NOT] NULL first: a CHECK that evaluates to NULL PASSES, so a bare "kind = 'BAN'" on a
        # NULL column would let a half-filled history through.
        sa.CheckConstraint(
            "(last_restriction_kind IS NULL AND last_http_status IS NULL AND last_restriction_at IS NULL) OR "
            "(last_restriction_kind IS NOT NULL AND last_http_status IS NOT NULL AND last_restriction_at IS NOT NULL "
            "AND ((last_restriction_kind = 'RATE_LIMIT' AND last_http_status = 429) OR "
            "(last_restriction_kind = 'BAN' AND last_http_status = 418) OR "
            "(last_restriction_kind = 'GEO' AND last_http_status = 451)))",
            name=op.f("ck_provider_state_last_restriction_valid")),
        sa.CheckConstraint("requested_wait_s IS NULL OR requested_wait_s > 0",
                           name=op.f("ck_provider_state_requested_wait_positive")),
    )
    op.execute("INSERT INTO provider_state (provider, updated_at) VALUES ('binance_spot', CURRENT_TIMESTAMP)")


def downgrade() -> None:
    # ERASES every persistent restriction: ban, cooldown, manual block, strikes and the in-flight marker (and its epoch,
    # which restarts at 0 after the next upgrade). A provider ban in force at the provider is then forgotten here.
    # STOP EVERY WORKER FIRST, and never run this against an operational database automatically.
    op.drop_table("provider_state")
