"""出货台账：加密买家 ID 列加宽 128→512（2026-12-09 真实只读验收抓到超长）。

Revision ID: e4c6d8f0a2b5
Revises: a3b5c7d9e1f4
Create Date: 2026-12-09
"""
import sqlalchemy as sa
from alembic import op

revision = "e4c6d8f0a2b5"
down_revision = "a3b5c7d9e1f4"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("jst_shipments") as batch:
        batch.alter_column("shop_buyer_id", existing_type=sa.String(128), type_=sa.String(512), existing_nullable=True)


def downgrade() -> None:
    with op.batch_alter_table("jst_shipments") as batch:
        batch.alter_column("shop_buyer_id", existing_type=sa.String(512), type_=sa.String(128), existing_nullable=True)