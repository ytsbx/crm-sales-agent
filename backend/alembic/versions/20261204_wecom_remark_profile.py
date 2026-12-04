"""企微备注手机号 / 备注企业

Revision ID: c8d3f5a7b910
Revises: a7c2e4f6d8b0
Create Date: 2026-12-04

员工在企微里给客户填的「手机号」「企业名」只挂在跟进关系
（`follow_user.remark_mobiles` / `remark_corp_name`）上，`external_contact`
里没有这两个字段，所以以前无论同步多少次都拿不到。这里补两列存下来，
客户详情的「手机」再由同步任务补齐（空才补，不覆盖人工维护）。
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "c8d3f5a7b910"
down_revision: str | Sequence[str] | None = "a7c2e4f6d8b0"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "wecom_follow_relationships",
        sa.Column("remark_mobile", sa.String(length=32), nullable=True),
    )
    op.add_column(
        "wecom_follow_relationships",
        sa.Column("remark_corp_name", sa.String(length=128), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("wecom_follow_relationships", "remark_corp_name")
    op.drop_column("wecom_follow_relationships", "remark_mobile")
