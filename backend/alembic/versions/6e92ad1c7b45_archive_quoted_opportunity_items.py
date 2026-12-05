"""Keep opportunity items referenced by quotes when removing them from the current list.

Revision ID: 6e92ad1c7b45
Revises: b3e7c1a9d5f2
"""

import sqlalchemy as sa
from alembic import op


revision = "6e92ad1c7b45"
down_revision = "b3e7c1a9d5f2"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("opportunity_items", sa.Column("archived_at", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    archived = op.get_bind().execute(sa.text(
        "SELECT 1 FROM opportunity_items WHERE archived_at IS NOT NULL LIMIT 1"
    )).scalar()
    if archived:
        raise RuntimeError("归档后不能直接移除字段，否则历史需求会重新出现在当前清单")
    op.drop_column("opportunity_items", "archived_at")
