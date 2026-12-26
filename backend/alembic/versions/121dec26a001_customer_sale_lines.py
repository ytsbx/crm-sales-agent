"""Store calculated product sales without duplicating the source documents."""
from alembic import op
import sqlalchemy as sa

revision = "121dec26a001"
down_revision = "121dec23a001"
branch_labels = depends_on = None


def upgrade():
    op.create_table(
        "customer_sale_lines",
        sa.Column("shipment_id", sa.BigInteger, primary_key=True),
        sa.Column("position", sa.Integer, primary_key=True),
        sa.Column("signature", sa.String(32), nullable=False),
        sa.Column("checked_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("distribution", sa.Boolean, nullable=False),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("code", sa.Text),
        sa.Column("name", sa.Text),
        sa.Column("quantity", sa.Numeric),
        sa.Column("price", sa.Numeric),
        sa.Column("amount", sa.Numeric),
    )


def downgrade():
    op.drop_table("customer_sale_lines")
