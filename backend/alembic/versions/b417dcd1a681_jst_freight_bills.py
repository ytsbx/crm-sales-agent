"""JST adopted domestic freight costs, independent of receivables."""
import sqlalchemy as sa
from alembic import op

revision = 'b417dcd1a681'
down_revision = 'fe71bc2901da'
branch_labels = depends_on = None


def upgrade():
    op.create_table('jst_freight_bills',
        sa.Column('io_id', sa.BigInteger(), primary_key=True, autoincrement=False),
        sa.Column('o_id', sa.BigInteger(), nullable=False),
        sa.Column('route', sa.JSON(), nullable=True),
        sa.Column('shipped_on', sa.Date(), nullable=False),
        sa.Column('tracking', sa.String(128), nullable=False),
        sa.Column('shop_id', sa.String(32), nullable=False),
        sa.Column('amount', sa.Numeric(18, 4)),
        sa.Column('checked_at', sa.DateTime(timezone=True), nullable=False))
    op.create_index('ix_jst_freight_bills_shipped_on', 'jst_freight_bills', ['shipped_on'])
    op.create_index('ix_jst_freight_bills_tracking', 'jst_freight_bills', ['tracking'])


def downgrade():
    op.drop_table('jst_freight_bills')
