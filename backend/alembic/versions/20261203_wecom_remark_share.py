"""企微备注共享开关

Revision ID: a7c2e4f6d8b0
Revises: 76d3ea02c91b
Create Date: 2026-12-03

企微备注默认只有备注人自己可见；员工在 CRM 里勾选后才对本客户的其他
跟进人展示。数据库只加一个布尔列，不改 `remark` 本身。
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "a7c2e4f6d8b0"
down_revision: str | Sequence[str] | None = "76d3ea02c91b"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "wecom_follow_relationships",
        sa.Column(
            "remark_shared",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
    )


def downgrade() -> None:
    op.drop_column("wecom_follow_relationships", "remark_shared")
