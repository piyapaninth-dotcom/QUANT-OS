"""The single-worker lease: worker_lease, with its one row (Milestone 2.3b, D-017).

Revision ID: 0003
Revises: 0002
Created: 2026-12-08. Written by hand, then checked against tradeplat/db.py with `alembic check` (D-010).

The row is inserted here so that the fencing token has one home from the start: the application never creates it.
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0003"
down_revision: str | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "worker_lease",
        sa.Column("name", sa.String(length=32), nullable=False),
        sa.Column("holder_id", sa.String(length=36), nullable=True),
        sa.Column("fencing_token", sa.BigInteger(), nullable=False),
        sa.Column("acquired_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("heartbeat_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("holder_label", sa.String(length=64), nullable=True),
        sa.PrimaryKeyConstraint("name", name=op.f("pk_worker_lease")),
        sa.CheckConstraint("fencing_token >= 0", name=op.f("ck_worker_lease_token_nonneg")),
        sa.CheckConstraint(
            "(holder_id IS NULL AND acquired_at IS NULL AND heartbeat_at IS NULL AND expires_at IS NULL) OR "
            "(holder_id IS NOT NULL AND acquired_at IS NOT NULL AND heartbeat_at IS NOT NULL "
            "AND expires_at IS NOT NULL)",
            name=op.f("ck_worker_lease_held_or_free")),
    )
    op.execute("INSERT INTO worker_lease (name, fencing_token) VALUES ('market_sync', 0)")


def downgrade() -> None:
    # Loses the fencing token: it restarts at 0 after the next upgrade. STOP EVERY WORKER FIRST.
    op.drop_table("worker_lease")
