"""产品分类字典、产品分类字段、聚水潭改名待确认

- 产品大类 / 款式分类复用 dictionary_items，产品表只存 code；
- 聚水潭父级款名单独存基线，改名不覆盖本地业务名；
- 新增 product_name_changes，管理员确认后才落本地名称。
"""

from alembic import op
import sqlalchemy as sa


revision = "c9a4e1f7b2d8"
down_revision = "b7c3d5e92a41"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("products", sa.Column("jst_style_name", sa.String(length=200), nullable=True))
    op.add_column("products", sa.Column("product_category_code", sa.String(length=64), nullable=True))
    op.add_column("products", sa.Column("style_category_code", sa.String(length=64), nullable=True))
    op.create_index("ix_products_product_category_code", "products", ["product_category_code"])
    op.create_index("ix_products_style_category_code", "products", ["style_category_code"])

    op.create_table(
        "product_name_changes",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True, nullable=False),
        sa.Column("entity_type", sa.String(length=16), nullable=False),
        sa.Column("entity_id", sa.BigInteger(), nullable=False),
        sa.Column("product_id", sa.BigInteger(), sa.ForeignKey("products.id"), nullable=False),
        sa.Column("local_name", sa.String(length=200), nullable=False),
        sa.Column("external_name", sa.String(length=200), nullable=False),
        sa.Column("source", sa.String(length=16), nullable=False, server_default="JST"),
        sa.Column("status", sa.String(length=16), nullable=False, server_default="pending"),
        sa.Column("notified_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("resolved_by", sa.BigInteger(), nullable=True),
        sa.Column("resolution", sa.String(length=32), nullable=True),
        sa.Column("note", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
    )
    op.create_index(
        "uq_product_name_change_pending",
        "product_name_changes",
        ["entity_type", "entity_id"],
        unique=True,
        postgresql_where=sa.text("status = 'pending'"),
    )
    op.create_index(
        "ix_product_name_change_product",
        "product_name_changes",
        ["product_id", "status"],
    )

    # 先按截图里的示例播种；后续在 系统设置 → 数据字典 里增删，不再写死在前端。
    op.execute(
        """
        INSERT INTO dictionary_items (type, code, label, sort_no, enabled)
        VALUES
            ('product_category', 'bathtub', '浴桶', 10, true),
            ('product_category', 'inflatable_pool', '充气泳池', 20, true),
            ('product_category', 'non_inflatable_pool', '免充气泳池', 30, true),
            ('product_style_category', 'one_click_fold_g', '一键折叠G版', 10, true),
            ('product_style_category', 'one_click_fold_oval', '一键折叠椭圆', 20, true),
            ('product_style_category', 'qiaoqiao_round_bathtub', '七巧圆形浴桶', 30, true)
        ON CONFLICT (type, code) DO NOTHING
        """
    )


def downgrade() -> None:
    # 只清理由本迁移播种、且没有产品在引用的项；升级前已存在的同 code 字典项
    # （`ON CONFLICT DO NOTHING` 没插进去）不在这里误删。
    op.execute(
        """
        DELETE FROM dictionary_items AS d
        WHERE d.type IN ('product_category', 'product_style_category')
          AND d.code IN (
              'bathtub', 'inflatable_pool', 'non_inflatable_pool',
              'one_click_fold_g', 'one_click_fold_oval', 'qiaoqiao_round_bathtub'
          )
          AND NOT EXISTS (
              SELECT 1 FROM products AS p
              WHERE p.product_category_code = d.code
                 OR p.style_category_code = d.code
          )
        """
    )
    op.drop_index("ix_product_name_change_product", table_name="product_name_changes")
    op.drop_index(
        "uq_product_name_change_pending",
        table_name="product_name_changes",
        postgresql_where=sa.text("status = 'pending'"),
    )
    op.drop_table("product_name_changes")
    op.drop_index("ix_products_style_category_code", table_name="products")
    op.drop_index("ix_products_product_category_code", table_name="products")
    op.drop_column("products", "style_category_code")
    op.drop_column("products", "product_category_code")
    op.drop_column("products", "jst_style_name")
