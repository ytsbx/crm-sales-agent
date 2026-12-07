"""客户加法定代表人

合同甲方段和开票资料都要「法定代表人」，客户表原来没有这一列：
每份合同现填、填完也存不回去，下次再手打一遍。
加上这列之后，合同页能带出、能回写（2026-12-07 主人确认"加"）。

Revision ID: b7c3d5e92a41
Revises: e91a4c7b2f38
Create Date: 2026-12-07
"""

from alembic import op
import sqlalchemy as sa


revision = "b7c3d5e92a41"
down_revision = "e91a4c7b2f38"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "customers",
        sa.Column("legal_person", sa.String(length=64), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("customers", "legal_person")
