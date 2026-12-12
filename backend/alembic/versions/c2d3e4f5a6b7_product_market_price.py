"""product_costs 增加 market_price（聚水潭吊牌价）

Revision ID: c2d3e4f5a6b7
Revises: b1c2d3e4f5a6
Create Date: 2026-12-12

产品信息卡按《产品身份卡 · 销售版》对齐口径后，"出厂价"取聚水潭 sale_price
（基本售价/分销供货价），"建议零售价"要单独一列，来源是聚水潭 market_price（市场价/吊牌价）。
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "c2d3e4f5a6b7"
down_revision = "b1c2d3e4f5a6"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "product_costs",
        sa.Column("market_price", sa.Numeric(14, 4), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("product_costs", "market_price")
