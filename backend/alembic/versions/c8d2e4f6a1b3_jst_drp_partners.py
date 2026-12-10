"""分销商名字字典：drp_co_id → 名字（2026-12-10 主人：分销商按单/列表带名字，不建客户档案）。

Revision ID: c8d2e4f6a1b3
Revises: fe9a7c15b302
Create Date: 2026-12-10
"""
from alembic import op
import sqlalchemy as sa

revision = "c8d2e4f6a1b3"
down_revision = "fe9a7c15b302"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "jst_drp_partners",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("drp_co_id", sa.String(32), nullable=False),
        sa.Column("name", sa.String(128), nullable=True),
        sa.Column("salesman", sa.String(64), nullable=True),
        sa.Column("status", sa.String(16), nullable=True),
        sa.Column("modified", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint("drp_co_id", name="uq_jst_drp_partners_drp_co_id"),
    )
    op.create_index("ix_jst_drp_partners_drp_co_id", "jst_drp_partners", ["drp_co_id"])


def downgrade():
    op.drop_index("ix_jst_drp_partners_drp_co_id", table_name="jst_drp_partners")
    op.drop_table("jst_drp_partners")
