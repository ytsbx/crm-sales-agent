"""订单接号：sales_orders 加 jst_o_id（聚水潭内部订单号），台账按它挂单＋路B兜底。

Revision ID: f5a7c9e1b3d6
Revises: e4c6d8f0a2b5
Create Date: 2026-12-09
"""
import sqlalchemy as sa
from alembic import op

revision = "f5a7c9e1b3d6"
down_revision = "e4c6d8f0a2b5"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("sales_orders", sa.Column("jst_o_id", sa.String(64), nullable=True))
    op.create_index("ix_sales_orders_jst_o_id", "sales_orders", ["jst_o_id"])


def downgrade() -> None:
    op.drop_index("ix_sales_orders_jst_o_id", table_name="sales_orders")
    op.drop_column("sales_orders", "jst_o_id")