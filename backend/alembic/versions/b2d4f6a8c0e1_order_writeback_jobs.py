"""订单写回聚水潭出箱队列（二期第 2 步）。

Revision ID: b2d4f6a8c0e1
Revises: f5a7c9e1b3d6
Create Date: 2026-12-09
"""
import sqlalchemy as sa
from alembic import op

revision = "b2d4f6a8c0e1"
down_revision = "f5a7c9e1b3d6"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "jst_order_writeback_jobs",
        sa.Column("id", sa.BigInteger, primary_key=True, autoincrement=True),
        sa.Column("kind", sa.String(8), nullable=False, server_default="create"),
        sa.Column("order_id", sa.BigInteger, sa.ForeignKey("sales_orders.id"), nullable=False),
        sa.Column("shop_id", sa.String(32), nullable=False),
        sa.Column("shop_name", sa.String(128), nullable=True),
        sa.Column("payload", sa.JSON, nullable=False),
        sa.Column("status", sa.String(16), nullable=False, server_default="pending"),
        sa.Column("attempts", sa.BigInteger, nullable=False, server_default="0"),
        sa.Column("last_error", sa.Text, nullable=True),
        sa.Column("jst_o_id", sa.String(64), nullable=True),
        sa.Column("created_by", sa.BigInteger, nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )
    op.create_index("ix_jst_order_writeback_jobs_status", "jst_order_writeback_jobs", ["status"])
    op.create_index("ix_jst_order_writeback_jobs_order", "jst_order_writeback_jobs", ["order_id"])


def downgrade() -> None:
    op.drop_index("ix_jst_order_writeback_jobs_order", table_name="jst_order_writeback_jobs")
    op.drop_index("ix_jst_order_writeback_jobs_status", table_name="jst_order_writeback_jobs")
    op.drop_table("jst_order_writeback_jobs")