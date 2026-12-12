"""报价开票类型、税点和税额快照；旧版本保持NULL，不回算历史。

Revision ID: f3a4b5c6d7e8
Revises: e2f3a4b5c6d7
"""
from alembic import op
import sqlalchemy as sa
revision = 'f3a4b5c6d7e8'
down_revision = 'e2f3a4b5c6d7'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('quote_versions', sa.Column('invoice_type', sa.String(16), nullable=True))
    op.add_column('quote_versions', sa.Column('invoice_tax_rate', sa.Numeric(5,2), nullable=True))
    op.add_column('quote_versions', sa.Column('invoice_tax_amount', sa.Numeric(16,2), nullable=True))


def downgrade():
    for name in ('invoice_tax_amount','invoice_tax_rate','invoice_type'):
        op.drop_column('quote_versions',name)
