"""删除产品表不再使用的款式分类、产品大类、品牌字段。

Revision ID: 20261205_drop_prod_fields
Revises: d4f1a7c2e9b5
Create Date: 2026-12-05
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "20261205_drop_prod_fields"
down_revision: Union[str, None] = "d4f1a7c2e9b5"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # 生产 185 个产品这三个字段全部为空，删除列不会丢业务数据。
    op.drop_column("products", "product_line")
    op.drop_column("products", "category")
    op.drop_column("products", "brand")


def downgrade() -> None:
    op.add_column("products", sa.Column("product_line", sa.String(length=64), nullable=True))
    op.add_column("products", sa.Column("category", sa.String(length=64), nullable=True))
    op.add_column("products", sa.Column("brand", sa.String(length=64), nullable=True))
