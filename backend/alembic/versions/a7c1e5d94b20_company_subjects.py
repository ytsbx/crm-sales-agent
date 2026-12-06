"""我方签约主体档案 company_subjects。

Revision ID: a7c1e5d94b20
Revises: b845e7d19a02

口径：
- 只增一张表，不动任何既有表；合同表接入放在下一个 revision（先让档案可用）。
- 两个部分唯一索引：税号（空值不参与）、默认主体（全局至多一条）。
  部分索引在 PostgreSQL 与 SQLite 下都支持，本地测试库也能建。
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "a7c1e5d94b20"
down_revision: Union[str, Sequence[str], None] = "b845e7d19a02"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "company_subjects",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("name", sa.String(length=200), nullable=False),
        sa.Column("short_name", sa.String(length=64), nullable=True),
        sa.Column("credit_code", sa.String(length=32), nullable=True),
        sa.Column("address", sa.String(length=255), nullable=True),
        sa.Column("phone", sa.String(length=64), nullable=True),
        sa.Column("legal_person", sa.String(length=64), nullable=True),
        sa.Column("bank_name", sa.String(length=128), nullable=True),
        sa.Column("bank_account", sa.String(length=64), nullable=True),
        sa.Column("is_default", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("status", sa.String(length=16), server_default="active", nullable=False),
        sa.Column("remark", sa.String(length=255), nullable=True),
        sa.Column("created_by", sa.BigInteger(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )
    op.create_index("uq_company_subject_name", "company_subjects", ["name"], unique=True)
    op.create_index(
        "uq_company_subject_credit_code",
        "company_subjects",
        ["credit_code"],
        unique=True,
        postgresql_where=sa.text("credit_code IS NOT NULL AND credit_code <> ''"),
        sqlite_where=sa.text("credit_code IS NOT NULL AND credit_code <> ''"),
    )
    op.create_index(
        "uq_company_subject_default",
        "company_subjects",
        ["is_default"],
        unique=True,
        postgresql_where=sa.text("is_default"),
        sqlite_where=sa.text("is_default"),
    )


def downgrade() -> None:
    op.drop_index("uq_company_subject_default", table_name="company_subjects")
    op.drop_index("uq_company_subject_credit_code", table_name="company_subjects")
    op.drop_index("uq_company_subject_name", table_name="company_subjects")
    op.drop_table("company_subjects")
