"""联系人加「阿里巴巴」账号。

2026-12-08 主人口径：联系人的微信号、阿里巴巴、旺旺名称三个至少填一项
（手机号也算可联系渠道）。阿里巴巴店铺客户对接人常年在阿里平台沟通，
既没有手机也不加微信，只留旺旺账号，所以单独存一列，和微信号/旺旺
一样按联系方式脱敏规则保护。

Revision ID: f2b7c4d91e63
Revises: e8f3a1c6d294
Create Date: 2026-12-08
"""
from alembic import op
import sqlalchemy as sa


revision = "f2b7c4d91e63"
down_revision = "e8f3a1c6d294"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("contacts", sa.Column("alibaba", sa.String(length=64), nullable=True))


def downgrade() -> None:
    op.drop_column("contacts", "alibaba")
