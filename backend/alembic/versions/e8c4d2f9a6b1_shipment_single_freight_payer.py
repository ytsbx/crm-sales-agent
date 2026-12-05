"""Allow one customer-paid freight amount per shipment batch."""

import sqlalchemy as sa
from alembic import op

revision = "e8c4d2f9a6b1"
down_revision = "d2a8e4f691bc"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("order_shipment_batches") as batch:
        batch.add_column(sa.Column("customer_freight_amount", sa.Numeric(16, 2), nullable=True))
        batch.create_check_constraint(
            "ck_shipment_one_freight_payer",
            "company_freight_amount IS NULL OR customer_freight_amount IS NULL",
        )


def downgrade() -> None:
    with op.batch_alter_table("order_shipment_batches") as batch:
        batch.drop_constraint("ck_shipment_one_freight_payer", type_="check")
        batch.drop_column("customer_freight_amount")
