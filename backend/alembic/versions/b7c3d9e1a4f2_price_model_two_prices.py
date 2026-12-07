"""价格模型收口：出厂价 + 建议零售价，删除标准价/指导价和四项成本。

Revision ID: b7c3d9e1a4f2
Revises: d1b7e3f9c2a4
Create Date: 2026-12-07
"""
from alembic import op
import sqlalchemy as sa


revision = "b7c3d9e1a4f2"
down_revision = "d1b7e3f9c2a4"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("product_costs", sa.Column("factory_cost", sa.Numeric(14, 4), nullable=True))
    op.add_column("product_costs", sa.Column("sale_price", sa.Numeric(14, 4), nullable=True))
    op.add_column("product_costs", sa.Column("cost_complete", sa.Boolean(), nullable=True))

    # 迁移口径：
    # - 四项都填了 → factory_cost = 四项合计，cost_complete = true；
    # - 只填了一部分 → 仍按已知项合计，但 cost_complete = false（保留“不完整”事实）；
    # - 四项全空 → factory_cost = NULL，不能变成 0 元成本。
    op.execute(
        """
        UPDATE product_costs
        SET factory_cost = CASE
                WHEN purchase_cost IS NULL
                 AND production_cost IS NULL
                 AND package_cost IS NULL
                 AND processing_cost IS NULL
                THEN NULL
                ELSE COALESCE(purchase_cost, 0)
                   + COALESCE(production_cost, 0)
                   + COALESCE(package_cost, 0)
                   + COALESCE(processing_cost, 0)
            END,
            cost_complete = (
                purchase_cost IS NOT NULL
                AND production_cost IS NOT NULL
                AND package_cost IS NOT NULL
                AND processing_cost IS NOT NULL
            )
        """
    )

    op.drop_column("product_costs", "purchase_cost")
    op.drop_column("product_costs", "production_cost")
    op.drop_column("product_costs", "package_cost")
    op.drop_column("product_costs", "processing_cost")

    # 标准价和建议零售价合并；最低保护价留在 price_rules。
    op.drop_column("price_rules", "standard_price")
    op.drop_column("price_rules", "guide_price")


def downgrade() -> None:
    op.add_column("price_rules", sa.Column("standard_price", sa.Numeric(16, 4), nullable=True))
    op.add_column("price_rules", sa.Column("guide_price", sa.Numeric(16, 4), nullable=True))

    op.add_column("product_costs", sa.Column("purchase_cost", sa.Numeric(14, 4), nullable=True))
    op.add_column("product_costs", sa.Column("production_cost", sa.Numeric(14, 4), nullable=True))
    op.add_column("product_costs", sa.Column("package_cost", sa.Numeric(14, 4), nullable=True))
    op.add_column("product_costs", sa.Column("processing_cost", sa.Numeric(14, 4), nullable=True))

    # 只能近似回填：出厂价是总成本，无法还原四项拆分；把总成本放进采购成本，
    # 其余三项写 0，保证降级后仍能核价，但金额口径不再与原始拆分一致。
    op.execute(
        """
        UPDATE product_costs
        SET purchase_cost = factory_cost,
            production_cost = 0,
            package_cost = 0,
            processing_cost = 0
        WHERE factory_cost IS NOT NULL
        """
    )

    op.drop_column("product_costs", "cost_complete")
    op.drop_column("product_costs", "sale_price")
    op.drop_column("product_costs", "factory_cost")
