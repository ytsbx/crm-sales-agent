"""Separate internal company freight from customer charges."""
from alembic import op
import sqlalchemy as sa

revision = 'fe71bc2901da'
down_revision = 'de46fa47bc48'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('quote_charges', sa.Column('company_freight', sa.Numeric(16, 2), nullable=True))


def downgrade():
    op.drop_column('quote_charges', 'company_freight')
