"""出货明细改价留痕表：原价 / 改前改后 / 谁改 / 何时 / 原因。

Revision ID: d1e2f3a4b5c6
Revises: c8d2e4f6a1b3
"""

from alembic import op
import sqlalchemy as sa

revision = "d1e2f3a4b5c6"
down_revision = "c8d2e4f6a1b3"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "jst_shipment_price_changes",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("shipment_id", sa.BigInteger(), sa.ForeignKey("jst_shipments.id"), nullable=False),
        sa.Column("item_id", sa.BigInteger(), nullable=False),
        sa.Column("ioi_id", sa.BigInteger(), nullable=False),
        sa.Column("sku_id", sa.String(64), nullable=True),
        sa.Column("old_price", sa.Numeric(18, 4), nullable=True),
        sa.Column("new_price", sa.Numeric(18, 4), nullable=False),
        sa.Column("old_amount", sa.Numeric(18, 4), nullable=True),
        sa.Column("new_amount", sa.Numeric(18, 4), nullable=True),
        sa.Column("reason", sa.String(500), nullable=False),
        sa.Column("changed_by", sa.BigInteger(), nullable=False),
        sa.Column("changed_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_jst_price_changes_shipment", "jst_shipment_price_changes", ["shipment_id"])
    op.create_index("ix_jst_price_changes_ioi", "jst_shipment_price_changes", ["ioi_id", "id"])


def downgrade() -> None:
    op.drop_index("ix_jst_price_changes_ioi", table_name="jst_shipment_price_changes")
    op.drop_index("ix_jst_price_changes_shipment", table_name="jst_shipment_price_changes")
    op.drop_table("jst_shipment_price_changes")
