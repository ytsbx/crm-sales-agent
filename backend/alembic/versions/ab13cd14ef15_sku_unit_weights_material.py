"""单件毛净重和选填材料属性。"""
from alembic import op
import sqlalchemy as sa

revision = 'ab13cd14ef15'
down_revision = '91ddbc09a6b4'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('skus', sa.Column('unit_gross_weight', sa.Numeric(12, 3), nullable=True))
    op.add_column('skus', sa.Column('unit_net_weight', sa.Numeric(12, 3), nullable=True))
    op.add_column('skus', sa.Column('material_attributes', sa.JSON(), nullable=True))


def downgrade():
    op.drop_column('skus', 'material_attributes')
    op.drop_column('skus', 'unit_net_weight')
    op.drop_column('skus', 'unit_gross_weight')
