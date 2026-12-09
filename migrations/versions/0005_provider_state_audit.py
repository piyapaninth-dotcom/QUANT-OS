"""Audit trail for manual clearance of a provider block (Milestone 2.3, D-020 S7).

Revision ID: 0005
Revises: 0004
Created: 2026-12-09. Written by hand, then checked against tradeplat/db.py with `alembic check` (D-010).

0004 is left unchanged. One row per audited operator action; the clearance command writes it in the SAME transaction
as the provider_state change. shortcut: the table is not append-only at the database level (no trigger), so an operator
with SQL access can still edit it; add an immutability trigger if that becomes part of the threat model.
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0005"
down_revision: str | None = "0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "provider_state_audit",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("provider", sa.String(length=32), nullable=False),
        sa.Column("action", sa.String(length=32), nullable=False),
        sa.Column("operator", sa.String(length=64), nullable=False),
        sa.Column("reason", sa.String(length=500), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("previous_manual_block", sa.Boolean(), nullable=False),
        sa.Column("new_manual_block", sa.Boolean(), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_provider_state_audit")),
        sa.CheckConstraint("action = 'CLEAR_MANUAL_BLOCK'", name=op.f("ck_provider_state_audit_action_known")),
        sa.CheckConstraint("length(trim(operator)) > 0", name=op.f("ck_provider_state_audit_operator_set")),
        sa.CheckConstraint("length(trim(reason)) > 0", name=op.f("ck_provider_state_audit_reason_set")),
        sa.CheckConstraint("previous_manual_block AND NOT new_manual_block",
                           name=op.f("ck_provider_state_audit_clears_a_block")),
    )


def downgrade() -> None:
    # ERASES the audit history of manual clearances. Never run against an operational database automatically.
    op.drop_table("provider_state_audit")
