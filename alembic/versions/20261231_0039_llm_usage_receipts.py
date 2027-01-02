"""Add llm_usage_receipts for cross-restart daily usage accounting.

Revision ID: 20261231_0039
Revises: 20261118_0038
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "20261231_0039"
down_revision = "20261118_0038"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "llm_usage_receipts",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("mode", sa.String(length=32), nullable=False),
        sa.Column("settled_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("cost_micro_usd", sa.Integer(), server_default="0", nullable=False),
        sa.Column("is_synthetic", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.CheckConstraint(
            "mode IN ('study-coach', 'practice', 'transfer', 'authoring-assist')",
            name="llm_usage_receipt_mode_valid",
        ),
        sa.CheckConstraint("cost_micro_usd >= 0", name="llm_usage_receipt_cost_non_negative"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_llm_usage_receipts_mode", "llm_usage_receipts", ["mode"], unique=False)
    op.create_index(
        "ix_llm_usage_receipts_settled_at",
        "llm_usage_receipts",
        ["settled_at"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index("ix_llm_usage_receipts_settled_at", table_name="llm_usage_receipts")
    op.drop_index("ix_llm_usage_receipts_mode", table_name="llm_usage_receipts")
    op.drop_table("llm_usage_receipts")
