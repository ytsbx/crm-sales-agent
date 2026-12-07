"""合同生成草稿 contract_drafts。

Revision ID: c3e9b1a75d42
Revises: a7c1e5d94b20

口径（用户 2026-12-06）：
- 业务员先在系统里把合同要填的东西填完、存下来，再出 Word；
- 草稿**不占合同号、不进台账、不进审批**，只是"填到一半的工作台"；
- 只增一张表，不动 customers / contract_documents（回写客户档案另议，
  要动客户主数据必须先人工拍板）。
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "c3e9b1a75d42"
down_revision: Union[str, Sequence[str], None] = "a7c1e5d94b20"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "contract_drafts",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("customer_id", sa.BigInteger(), sa.ForeignKey("customers.id"), nullable=False),
        sa.Column(
            "subject_id", sa.BigInteger(), sa.ForeignKey("company_subjects.id"), nullable=False
        ),
        sa.Column(
            "quote_version_id",
            sa.BigInteger(),
            sa.ForeignKey("quote_versions.id"),
            nullable=True,
        ),
        sa.Column("doc_no", sa.String(length=32), nullable=True),
        sa.Column("sign_date", sa.Date(), nullable=True),
        # fields/items 整份存 JSON：模板加一格不用发迁移。
        # 与项目其它 JSON 列一致：PostgreSQL 用 JSONB，别的方言（本地 SQLite 测试）用普通 JSON。
        sa.Column(
            "fields",
            sa.JSON().with_variant(postgresql.JSONB(astext_type=sa.Text()), "postgresql"),
            nullable=False,
        ),
        sa.Column(
            "items",
            sa.JSON().with_variant(postgresql.JSONB(astext_type=sa.Text()), "postgresql"),
            nullable=False,
        ),
        sa.Column("last_exported_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_by", sa.BigInteger(), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index("ix_contract_draft_customer", "contract_drafts", ["customer_id"])
    op.create_index("ix_contract_draft_owner", "contract_drafts", ["created_by"])


def downgrade() -> None:
    op.drop_index("ix_contract_draft_owner", table_name="contract_drafts")
    op.drop_index("ix_contract_draft_customer", table_name="contract_drafts")
    op.drop_table("contract_drafts")
