"""客户与联系人增加阿里旺旺、阿里巴巴店铺字段。

Revision ID: c6f1a8d2e4b9
Revises: a9c4e2f7b1d8
Create Date: 2026-12-08
"""
from alembic import op
import sqlalchemy as sa


revision = "c6f1a8d2e4b9"
down_revision = "a9c4e2f7b1d8"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("customers", sa.Column("wangwang", sa.String(length=64), nullable=True))
    op.add_column(
        "customers",
        sa.Column("alibaba_shop", sa.String(length=200), nullable=True),
    )
    op.add_column("contacts", sa.Column("wangwang", sa.String(length=64), nullable=True))


def downgrade() -> None:
    op.drop_column("contacts", "wangwang")
    op.drop_column("customers", "alibaba_shop")
    op.drop_column("customers", "wangwang")
