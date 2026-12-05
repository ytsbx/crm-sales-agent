"""记录聚水潭启用标记，商品可用状态统一跟随来源。"""
from alembic import op
import sqlalchemy as sa
revision='b845e7d19a02'
down_revision='f9c1e2d3b4a5'
branch_labels=None
depends_on=None

def upgrade():
    op.add_column('skus',sa.Column('jst_enabled',sa.BigInteger(),nullable=True))

def downgrade():
    op.drop_column('skus','jst_enabled')
