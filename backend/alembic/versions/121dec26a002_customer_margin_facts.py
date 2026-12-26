"""Persist independent shipment margin results only."""
from alembic import op
import sqlalchemy as sa

revision = "121dec26a002"
down_revision = "121dec26a001"
branch_labels = depends_on = None


def upgrade():
    op.create_table(
        "customer_margin_facts",
        sa.Column("shipment_id", sa.BigInteger, primary_key=True, autoincrement=False),
        sa.Column("signature", sa.String(32), nullable=False),
        sa.Column("checked_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("result", sa.Text, nullable=False),
    )


def downgrade():
    op.drop_table("customer_margin_facts")
