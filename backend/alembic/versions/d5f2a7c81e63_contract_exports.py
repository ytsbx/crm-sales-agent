"""合同导出留底 contract_exports。

Revision ID: d5f2a7c81e63
Revises: c3e9b1a75d42

口径（用户 2026-12-06 拍板「留底」）：
- 每导出一次 Word 就钉一份字节 + 校验值 + 当时的金额与抬头快照；
- 只增不改：反复导出就多几行，本身就是"改了几版"的痕迹；
- **不占合同号、不进审批、不进 contract_documents 台账**——
  台账回答"签了没有"，这张表只回答"系统出过哪几份文件"；
- 字节落在 files 表（统一存储），这张表只存指针与元信息，不重复存文件。
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "d5f2a7c81e63"
down_revision: Union[str, Sequence[str], None] = "c3e9b1a75d42"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "contract_exports",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("customer_id", sa.BigInteger(), sa.ForeignKey("customers.id"), nullable=False),
        sa.Column(
            "subject_id", sa.BigInteger(), sa.ForeignKey("company_subjects.id"), nullable=False
        ),
        sa.Column(
            "draft_id", sa.BigInteger(), sa.ForeignKey("contract_drafts.id"), nullable=True
        ),
        sa.Column(
            "quote_version_id",
            sa.BigInteger(),
            sa.ForeignKey("quote_versions.id"),
            nullable=True,
        ),
        sa.Column("doc_no", sa.String(length=32), nullable=True),
        sa.Column("sign_date", sa.Date(), nullable=True),
        sa.Column("file_id", sa.BigInteger(), sa.ForeignKey("files.id"), nullable=False),
        sa.Column("file_name", sa.String(length=255), nullable=False),
        # 金额用 Numeric 不用 Float：合同上的钱不能有二进制误差（全项目口径）
        sa.Column("total_with_tax", sa.Numeric(precision=18, scale=2), nullable=True),
        sa.Column("item_count", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("pending_red_hints", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("created_by", sa.BigInteger(), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
    )
    op.create_index("ix_contract_export_customer", "contract_exports", ["customer_id"])
    op.create_index("ix_contract_export_draft", "contract_exports", ["draft_id"])


def downgrade() -> None:
    op.drop_index("ix_contract_export_draft", table_name="contract_exports")
    op.drop_index("ix_contract_export_customer", table_name="contract_exports")
    op.drop_table("contract_exports")
