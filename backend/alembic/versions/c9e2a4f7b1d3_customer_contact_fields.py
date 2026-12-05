"""客户档案自带联系方式：个人客户不另建联系人。

口径（2026-12-05 主人拍板）：
- 企业客户：客户 = 公司，人挂在公司下的「联系人」里，可以有很多位；
- 个人客户：客户就是本人，手机/微信/邮箱直接记在客户档案上，不再建一条
  同名的联系人 —— 同一个人被存两遍纯属历史结构（客户表原来没有联系方式列，
  手机号只能塞进联系人表）。
所以这里给 `customers` 补四列：

- phone / wechat / email：个人客户本人的联系方式；
- external_userid：企微好友的唯一标识，便于「这个人已经是客户了」的幂等判断
  与重复同步拦截（非空时才有意义，用普通索引而非唯一，避免历史重复数据挡迁移）。
"""
from alembic import op
import sqlalchemy as sa

revision = 'c9e2a4f7b1d3'
# 接在另一条同分支迁移之后，保持单一 head（两条都从 b7c14f2d9a83 分出来过）。
down_revision = 'f86bc17d9a20'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('customers', sa.Column('phone', sa.String(32), nullable=True))
    op.add_column('customers', sa.Column('wechat', sa.String(64), nullable=True))
    op.add_column('customers', sa.Column('email', sa.String(128), nullable=True))
    op.add_column('customers', sa.Column('external_userid', sa.String(128), nullable=True))
    op.create_index('ix_customers_external_userid', 'customers', ['external_userid'])


def downgrade():
    op.drop_index('ix_customers_external_userid', table_name='customers')
    op.drop_column('customers', 'external_userid')
    op.drop_column('customers', 'email')
    op.drop_column('customers', 'wechat')
    op.drop_column('customers', 'phone')
