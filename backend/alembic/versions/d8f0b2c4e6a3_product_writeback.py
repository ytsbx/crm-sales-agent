"""商品资料回写一档：产品补简称/备注两列 + 回写出箱表（2026-12-09 主人拍板）。

Revision ID: d8f0b2c4e6a3
Revises: c7e9a1b3d5f2
Create Date: 2026-12-09
"""
from alembic import op
import sqlalchemy as sa


revision = "d8f0b2c4e6a3"
down_revision = "c7e9a1b3d5f2"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("products", sa.Column("short_name", sa.String(length=200), nullable=True))
    op.add_column("products", sa.Column("remark", sa.Text(), nullable=True))
    op.create_table(
        "jst_writeback_jobs",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("product_id", sa.BigInteger(), nullable=False),
        sa.Column("sku_id", sa.BigInteger(), nullable=False),
        sa.Column("jst_sku_id", sa.String(length=64), nullable=False),
        sa.Column("jst_i_id", sa.String(length=64), nullable=False),
        sa.Column("payload", sa.JSON(), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("attempts", sa.BigInteger(), nullable=False),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("created_by", sa.BigInteger(), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["product_id"], ["products.id"]),
        sa.ForeignKeyConstraint(["sku_id"], ["skus.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_jst_writeback_jobs_status", "jst_writeback_jobs", ["status"])


def downgrade() -> None:
    op.drop_table("jst_writeback_jobs")
    op.drop_column("products", "remark")
    op.drop_column("products", "short_name")