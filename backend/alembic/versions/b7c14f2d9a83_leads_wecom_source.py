"""线索承接企微好友：来源标识、建议公司名。

企微好友本质是「人」（外部联系人），公司才是客户。原来归一直接建客户，
一个微信好友就是一个客户档案；改成先落线索，由添加人补公司信息后再转客户。
这三列是这条链路的锚点：
- external_userid：唯一的幂等键。同一个人再同步一次，认得出是同一条线索。
- wecom_contact_id：企微镜像行 id，回写关联时不用再按 external_userid 找。
- suggested_company：企微资料里的公司全称/简称/备注企业，只作草稿，转客户时由人确认。
"""
from alembic import op
import sqlalchemy as sa

revision = 'b7c14f2d9a83'
down_revision = '4a19d73c8b62'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('leads', sa.Column('external_userid', sa.String(128), nullable=True))
    op.add_column('leads', sa.Column('wecom_contact_id', sa.BigInteger(), nullable=True))
    op.add_column('leads', sa.Column('suggested_company', sa.String(200), nullable=True))
    # 部分唯一索引：只有带企微来源的线索受约束，手工线索的 NULL 不互相冲突。
    op.create_index(
        'uq_leads_external_userid',
        'leads',
        ['external_userid'],
        unique=True,
        postgresql_where=sa.text('external_userid IS NOT NULL'),
        sqlite_where=sa.text('external_userid IS NOT NULL'),
    )
    op.create_index('ix_leads_wecom_contact', 'leads', ['wecom_contact_id'])


def downgrade():
    op.drop_index('ix_leads_wecom_contact', table_name='leads')
    op.drop_index('uq_leads_external_userid', table_name='leads')
    op.drop_column('leads', 'suggested_company')
    op.drop_column('leads', 'wecom_contact_id')
    op.drop_column('leads', 'external_userid')
