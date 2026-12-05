"""大货/快递包装与渠道计费口径，历史值不回填、不重算。"""
from alembic import op
import sqlalchemy as sa
revision='a824d197ef30'
down_revision='20261205_drop_prod_fields'
branch_labels=None
depends_on=None

def upgrade():
    op.create_table('sku_warehouse_stocks',
        sa.Column('id',sa.BigInteger(),primary_key=True,autoincrement=True),
        sa.Column('sku_id',sa.BigInteger(),sa.ForeignKey('skus.id'),nullable=False),
        sa.Column('warehouse_code',sa.String(32),nullable=False),
        sa.Column('qty',sa.Numeric(18,3),nullable=True),
        sa.Column('order_lock',sa.Numeric(18,3),nullable=True),
        sa.Column('pick_lock',sa.Numeric(18,3),nullable=True),
        sa.Column('source_modified_at',sa.DateTime(timezone=True),nullable=True),
        sa.Column('synced_at',sa.DateTime(timezone=True),nullable=False),
        sa.UniqueConstraint('sku_id','warehouse_code',name='uq_sku_warehouse_stock'))
    for mode in ('bulk','express'):
        for key in ('length','width','height','gross_weight'):
            op.add_column('skus',sa.Column(f'{mode}_{key}',sa.Numeric(12,3),nullable=True))
    op.add_column('logistics_rates',sa.Column('weight_rule',sa.String(24),nullable=True))
    op.add_column('logistics_rates',sa.Column('volumetric_divisor',sa.Numeric(10,2),nullable=True))

def downgrade():
    op.drop_table('sku_warehouse_stocks')
    op.drop_column('logistics_rates','volumetric_divisor')
    op.drop_column('logistics_rates','weight_rule')
    for mode in ('bulk','express'):
        for key in ('length','width','height','gross_weight'):
            op.drop_column('skus',f'{mode}_{key}')
