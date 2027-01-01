"""Persist learner review pause windows.

Revision ID: 20261231_0039
Revises: 20261118_0038
Create Date: 2026-12-31
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "20261231_0039"
down_revision = "20261118_0038"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Add nullable pause-window timestamps on learners."""
    op.add_column(
        "learners",
        sa.Column("review_pause_started_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "learners",
        sa.Column("review_pause_until", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    """Drop pause-window timestamps."""
    with op.batch_alter_table("learners") as batch:
        batch.drop_column("review_pause_until")
        batch.drop_column("review_pause_started_at")
