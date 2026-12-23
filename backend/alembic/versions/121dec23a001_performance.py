"""Persist rolling sales facts and their change checkpoint."""
from alembic import op
import sqlalchemy as sa

revision = "121dec23a001"
down_revision = "121dec22a001"
branch_labels = depends_on = None


def upgrade():
    op.create_table("sales_performance_snapshot",
        sa.Column("id", sa.Integer, primary_key=True, autoincrement=False),
        sa.Column("payload", sa.LargeBinary, nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("verified_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("id = 1", name="ck_sales_snapshot_singleton"))


def downgrade():
    op.drop_table("sales_performance_snapshot")
