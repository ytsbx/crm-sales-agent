"""Local mirror of 聚水潭 business orders."""

from alembic import op
import sqlalchemy as sa

revision = "fe9a7c15b302"
down_revision = "b2d4f6a8c0e1"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "jst_orders",
        sa.Column("order_id", sa.BigInteger(), primary_key=True, autoincrement=False),
        sa.Column("ordered_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("online_order_no", sa.String(256), nullable=True),
        sa.Column("synced_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("payload", sa.JSON(), nullable=False),
    )
    op.create_index("ix_jst_orders_ordered_at", "jst_orders", ["ordered_at"])
    op.create_index("ix_jst_orders_online_order_no", "jst_orders", ["online_order_no"])


def downgrade():
    op.drop_table("jst_orders")
