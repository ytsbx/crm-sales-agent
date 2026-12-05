"""JST identity/images and CRM-owned packaging information; no money backfill."""
from alembic import op
import sqlalchemy as sa

revision = '4a19d73c8b62'
down_revision = 'c8d3f5a7b910'
branch_labels = None
depends_on = None

def upgrade():
    op.add_column('products', sa.Column('jst_style_code', sa.String(64), nullable=True))
    op.add_column('products', sa.Column('source_image_url', sa.Text(), nullable=True))
    op.create_unique_constraint('uq_products_jst_style_code', 'products', ['jst_style_code'])
    op.add_column('skus', sa.Column('jst_id', sa.String(64), nullable=True))
    op.add_column('skus', sa.Column('source_image_url', sa.Text(), nullable=True))
    op.create_unique_constraint('uq_skus_jst_id', 'skus', ['jst_id'])
    for name, scale in [('unit_package_volume',4), ('carton_length',3), ('carton_width',3),
                        ('carton_height',3), ('carton_weight',3), ('carton_extra_labor_cost',2)]:
        op.add_column('skus', sa.Column(name, sa.Numeric(12, scale), nullable=True))
    op.add_column('skus', sa.Column('outer_carton_code', sa.String(64), nullable=True))

def downgrade():
    for name in ['outer_carton_code','carton_extra_labor_cost','carton_weight','carton_height',
                 'carton_width','carton_length','unit_package_volume','source_image_url']:
        op.drop_column('skus', name)
    op.drop_constraint('uq_skus_jst_id', 'skus', type_='unique')
    op.drop_column('skus', 'jst_id')
    op.drop_constraint('uq_products_jst_style_code', 'products', type_='unique')
    op.drop_column('products', 'source_image_url')
    op.drop_column('products', 'jst_style_code')
