"""Join 0007 (network authorization, M2) and 0008 (paper journal, M5). Both follow 0006 and touch different tables.

Revision ID: 0009
Revises: 0007, 0008
"""
from collections.abc import Sequence

revision: str = "0009"
down_revision: str | Sequence[str] | None = ("0007", "0008")
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
