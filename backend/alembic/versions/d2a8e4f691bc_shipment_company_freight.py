"""Record the company share of shipment freight."""

import sqlalchemy as sa
from alembic import op


revision = "d2a8e4f691bc"
down_revision = "6e92ad1c7b45"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("order_shipment_batches", sa.Column("company_freight_amount", sa.Numeric(16, 2), nullable=True))


def downgrade() -> None:
    op.drop_column("order_shipment_batches", "company_freight_amount")
