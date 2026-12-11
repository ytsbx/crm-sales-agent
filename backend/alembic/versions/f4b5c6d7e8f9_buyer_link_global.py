"""买家对照改为按买家号全局唯一（跨店共用）

Revision ID: f4b5c6d7e8f9
Revises: f3a4b5c6d7e8

聚水潭 buyer_id 是全局买家档案，同一采购方在多家店下单是同一个号。
原唯一键 (shop_id, buyer_id) 会让换店下单重新落到待归属，改为只按 buyer_id。
shop_id 保留，仅作首次确认来源记录。
"""
from alembic import op

revision = 'f4b5c6d7e8f9'
down_revision = 'f3a4b5c6d7e8'
branch_labels = None
depends_on = None


def upgrade():
    op.drop_constraint('uq_jst_buyer_links_shop_buyer', 'jst_buyer_links', type_='unique')
    op.create_unique_constraint('uq_jst_buyer_links_buyer', 'jst_buyer_links', ['buyer_id'])


def downgrade():
    op.drop_constraint('uq_jst_buyer_links_buyer', 'jst_buyer_links', type_='unique')
    op.create_unique_constraint(
        'uq_jst_buyer_links_shop_buyer', 'jst_buyer_links', ['shop_id', 'buyer_id'])
