"""联系人去掉座机字段。

2026-12-08 主人口径：联系渠道只认 手机 / 微信号 / 旺旺，座机整体移除。

为什么删而不是留着不用：界面上**从来没有**座机的输入框（联系人弹窗只有
一个「联系方式」绑手机号），但校验、脱敏、搜索、模板令牌（`{{contact.phone}}`）、
OA 询价单拼格都在读它。留着就是一条"能存不能填"的暗渠道：谁写进库都能过校验，
业务侧却看不到也改不了。线上 414 个联系人里只有 1 条有值，值是字面的「无」。

upgrade 前先把"只有座机、没有手机"的行挪到 mobile，避免别的环境丢真实号码
（本库实测 0 行受影响）。

Revision ID: d7e2f9a14c83
Revises: c6f1a8d2e4b9
Create Date: 2026-12-08
"""
from alembic import op
import sqlalchemy as sa


revision = "d7e2f9a14c83"
down_revision = "c6f1a8d2e4b9"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # 先兜数据：只有座机没有手机的，把座机值挪到手机号，宁可变"手机"也别丢号码。
    op.execute(
        """
        UPDATE contacts
           SET mobile = phone
         WHERE (mobile IS NULL OR btrim(mobile) = '')
           AND phone IS NOT NULL
           AND btrim(phone) <> ''
        """
    )
    op.drop_column("contacts", "phone")


def downgrade() -> None:
    op.add_column("contacts", sa.Column("phone", sa.String(length=32), nullable=True))
