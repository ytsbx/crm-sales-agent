"""线索共同跟进人：企微加过的同事都能在线索中心看到同一条线索。

口径（2026-12-05 主人拍板）：
- 企业微信加过的好友，生成线索时把**所有能对上 CRM 账号的跟进人**都记下来，
  不只记「添加人」一个；否则其余加过的人在线索中心看不到；
- 任何一位跟进人都可以转化；转化时其余跟进人同步成为客户跟进人。

表结构与 `customer_followers` 对齐（部分唯一索引只约束有效行，软删后可重新加入）。
历史线索只有 2 条，顺手把现有负责人补成跟进人，保证「负责人能看到自己名下线索」
在新旧两套口径下一致。
"""
from alembic import op
import sqlalchemy as sa

revision = 'd4f1a7c2e9b5'
down_revision = 'c9e2a4f7b1d3'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'lead_followers',
        sa.Column('id', sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column('lead_id', sa.BigInteger(), sa.ForeignKey('leads.id', ondelete='CASCADE'), nullable=False),
        sa.Column('user_id', sa.BigInteger(), sa.ForeignKey('users.id'), nullable=False),
        sa.Column('source', sa.String(32), nullable=False, server_default='wecom'),
        sa.Column('created_by', sa.BigInteger(), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column('deleted_at', sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index(
        'uq_lead_followers_active', 'lead_followers', ['lead_id', 'user_id'],
        unique=True, postgresql_where=sa.text('deleted_at IS NULL'),
        sqlite_where=sa.text('deleted_at IS NULL'),
    )
    op.create_index('ix_lead_followers_lead', 'lead_followers', ['lead_id'])
    op.create_index('ix_lead_followers_user', 'lead_followers', ['user_id'])
    op.execute(sa.text(
        """
        INSERT INTO lead_followers (lead_id, user_id, source, created_at, updated_at)
        SELECT id, owner_id, 'backfill', now(), now()
        FROM leads
        WHERE owner_id IS NOT NULL AND deleted_at IS NULL
        ON CONFLICT DO NOTHING
        """
    ))


def downgrade():
    op.drop_index('ix_lead_followers_user', table_name='lead_followers')
    op.drop_index('ix_lead_followers_lead', table_name='lead_followers')
    op.drop_index('uq_lead_followers_active', table_name='lead_followers')
    op.drop_table('lead_followers')
