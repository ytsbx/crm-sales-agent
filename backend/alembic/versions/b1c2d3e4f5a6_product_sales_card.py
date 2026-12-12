"""产品信息卡 · 销售版字段

Revision ID: b1c2d3e4f5a6
Revises: a8d3f1c6b2e7
Create Date: 2026-12-12

把《产品身份卡 · 销售版》模板里系统还没有的列补上：
- products.department_id：归属部门；
- skus 上的销售资料九列（标配清单 / 交期 / 单件成本 / 三条卖点 / 适用场景 / 对标竞品 / 审核人）。

出厂价、建议零售价沿用价格中心的 product_costs，不在这里重复建列；
最低折扣用 price_rules.minimum_price 换算，也不重复建列。
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "b1c2d3e4f5a6"
down_revision = "a8d3f1c6b2e7"
branch_labels = None
depends_on = None


CARD_COLUMNS = [
    ("standard_package", sa.String(500)),
    ("lead_time_days", sa.BigInteger()),
    ("unit_cost", sa.Numeric(14, 4)),
    ("selling_point_1", sa.String(200)),
    ("selling_point_2", sa.String(200)),
    ("selling_point_3", sa.String(200)),
    ("usage_scenario", sa.String(200)),
    ("competitor_diff", sa.Text()),
    ("reviewer", sa.String(64)),
]


def upgrade() -> None:
    op.add_column(
        "products",
        sa.Column("department_id", sa.BigInteger(), nullable=True),
    )
    op.create_foreign_key(
        "fk_products_department_id", "products", "departments",
        ["department_id"], ["id"],
    )
    for name, column_type in CARD_COLUMNS:
        op.add_column("skus", sa.Column(name, column_type, nullable=True))


def downgrade() -> None:
    for name, _ in reversed(CARD_COLUMNS):
        op.drop_column("skus", name)
    op.drop_constraint("fk_products_department_id", "products", type_="foreignkey")
    op.drop_column("products", "department_id")
