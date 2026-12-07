"""合同草稿编号唯一

合同编号改成系统自动取号（CT+日期+4 位流水）后，唯一性要在库里兜一层：
取号器保证并发不重，但"手工改库 / 计数器被清 / 两条路径同时写"仍可能撞。
加一个部分唯一索引（空值不参与），撞了直接报错，而不是悄悄出现两张同号合同。

Revision ID: e91a4c7b2f38
Revises: d5f2a7c81e63
Create Date: 2026-12-07
"""

from alembic import op
import sqlalchemy as sa


revision = "e91a4c7b2f38"
down_revision = "d5f2a7c81e63"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_index(
        "uq_contract_drafts_doc_no",
        "contract_drafts",
        ["doc_no"],
        unique=True,
        postgresql_where=sa.text("doc_no IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_index("uq_contract_drafts_doc_no", table_name="contract_drafts")
