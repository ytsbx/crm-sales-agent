"""企微备注改为默认共享。

2026-12-08 主人口径：备注拉下来就对这家客户的其他跟进人可见，谁想私密再自己关。

改之前是「备注是员工私产，默认不共享」，结果线上 5,729 条跟进关系里
**有备注内容的 5,729 条、勾了共享的 0 条** —— 没人会去点那个开关，
等于所有人的企微备注都锁在自己账号里，客户详情整列看不到东西。

这里只改默认值和存量数据，语义不变：`remark_shared=true` 仍是「共享」，
`false` 仍是「仅自己」。之后员工主动关掉的不会被同步覆盖。

Revision ID: e8f3a1c6d294
Revises: d7e2f9a14c83
Create Date: 2026-12-08
"""
from alembic import op
import sqlalchemy as sa


revision = "e8f3a1c6d294"
down_revision = "d7e2f9a14c83"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.alter_column(
        "wecom_follow_relationships",
        "remark_shared",
        server_default=sa.text("true"),
    )
    # 存量一律置为共享：旧口径下没人勾过（实测 0 条 true），不存在覆盖个人意愿。
    op.execute("UPDATE wecom_follow_relationships SET remark_shared = true")


def downgrade() -> None:
    op.alter_column(
        "wecom_follow_relationships",
        "remark_shared",
        server_default=sa.text("false"),
    )
    # 不回滚数据：改完之后员工可能主动关过一些，无法与「本来就没勾」区分，
    # 强行置 false 会把他们的共享意愿抹掉。
