"""Keep confirmed CRM quote versions on original JST orders."""
from alembic import op
import sqlalchemy as sa

revision = 'de46fa47bc48'
down_revision = 'cd35ef36ab37'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('jst_orders', sa.Column('quote_version_id', sa.BigInteger(), sa.ForeignKey('quote_versions.id')))
    op.create_index('ix_jst_orders_quote_version_id', 'jst_orders', ['quote_version_id'])
    op.add_column('jst_orders', sa.Column('quote_customer_id', sa.BigInteger()))
    op.add_column('jst_orders', sa.Column('quote_linked_by', sa.BigInteger()))
    op.add_column('jst_orders', sa.Column('quote_linked_at', sa.DateTime(timezone=True)))
    op.add_column('jst_orders', sa.Column('quote_freight', sa.Numeric(16, 2)))


def downgrade():
    op.drop_index('ix_jst_orders_quote_version_id', table_name='jst_orders')
    for key in ('quote_version_id', 'quote_customer_id', 'quote_linked_by', 'quote_linked_at', 'quote_freight'):
        op.drop_column('jst_orders', key)
