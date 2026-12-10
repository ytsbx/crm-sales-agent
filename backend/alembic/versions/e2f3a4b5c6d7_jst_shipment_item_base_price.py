"""出库明细补存「这张单当时的基础售价」快照，供单价核对与差额展示。

Revision ID: e2f3a4b5c6d7
Revises: d1e2f3a4b5c6
"""

from alembic import op
import sqlalchemy as sa

revision = "e2f3a4b5c6d7"
down_revision = "d1e2f3a4b5c6"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("jst_shipment_items", sa.Column("base_price", sa.Numeric(18, 4), nullable=True))


def downgrade() -> None:
    op.drop_column("jst_shipment_items", "base_price")
