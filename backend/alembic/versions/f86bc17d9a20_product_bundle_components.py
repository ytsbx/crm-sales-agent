"""销售组合套装及来源组成。"""
from alembic import op
import sqlalchemy as sa

revision = 'f86bc17d9a20'
# 客户字段迁移 c9e2a4f7b1d3 已接在本迁移之后，本迁移固定接 b7。
down_revision = 'b7c14f2d9a83'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('skus', sa.Column('jst_bundle_code', sa.String(64), nullable=True))
    op.create_unique_constraint('uq_skus_jst_bundle_code', 'skus', ['jst_bundle_code'])
    op.create_table('sku_bundle_components',
                    sa.Column('id', sa.BigInteger(), primary_key=True, autoincrement=True),
                    sa.Column('bundle_sku_id', sa.BigInteger(), sa.ForeignKey('skus.id'), nullable=False),
                    sa.Column('component_code', sa.String(64), nullable=False),
                    sa.Column('quantity', sa.Numeric(12, 3), nullable=False))
    op.create_index('uq_sku_bundle_component', 'sku_bundle_components', ['bundle_sku_id','component_code'], unique=True)
    op.create_index('ix_bundle_component_code', 'sku_bundle_components', ['component_code','bundle_sku_id'])


def downgrade():
    op.drop_table('sku_bundle_components')
    op.drop_constraint('uq_skus_jst_bundle_code', 'skus', type_='unique')
    op.drop_column('skus', 'jst_bundle_code')
