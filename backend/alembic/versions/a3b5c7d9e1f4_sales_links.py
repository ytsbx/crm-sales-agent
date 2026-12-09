"""业务员映射字典表：聚水潭单上人名 → CRM 员工（2026-12-09 主人拍板）。

Revision ID: a3b5c7d9e1f4
Revises: d8f0b2c4e6a3
Create Date: 2026-12-09
"""
from alembic import op
import sqlalchemy as sa


revision = "a3b5c7d9e1f4"
down_revision = "d8f0b2c4e6a3"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "jst_sales_links",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("jst_name", sa.String(length=128), nullable=False),
        sa.Column("user_id", sa.BigInteger(), nullable=True),
        sa.Column("source", sa.String(length=16), nullable=False),
        sa.Column("confirmed_by", sa.BigInteger(), nullable=True),
        sa.Column("confirmed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"]),
        sa.ForeignKeyConstraint(["confirmed_by"], ["users.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("jst_name", name="uq_jst_sales_links_name"),
    )
    op.create_index("ix_jst_sales_links_user_id", "jst_sales_links", ["user_id"])


def downgrade() -> None:
    op.drop_table("jst_sales_links")