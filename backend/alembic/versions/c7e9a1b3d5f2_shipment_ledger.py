"""出货台账四张表：主表/明细/买家对照/分销商对照（2026-12-09 主人确认清单）。

Revision ID: c7e9a1b3d5f2
Revises: f2b7c4d91e63
Create Date: 2026-12-09
"""
from alembic import op
import sqlalchemy as sa


revision = "c7e9a1b3d5f2"
down_revision = "f2b7c4d91e63"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "jst_shipments",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("io_id", sa.BigInteger(), nullable=False),
        sa.Column("o_id", sa.BigInteger(), nullable=True),
        sa.Column("so_id", sa.String(length=64), nullable=True),
        sa.Column("shop_id", sa.String(length=32), nullable=False),
        sa.Column("shop_name", sa.String(length=128), nullable=True),
        sa.Column("io_date", sa.DateTime(timezone=True), nullable=True),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("order_type", sa.String(length=64), nullable=True),
        sa.Column("drp_co_id_from", sa.String(length=32), nullable=True),
        sa.Column("labels", sa.String(length=512), nullable=True),
        sa.Column("buyer_id", sa.String(length=64), nullable=True),
        sa.Column("shop_buyer_id", sa.String(length=128), nullable=True),
        sa.Column("receiver_name", sa.String(length=128), nullable=True),
        sa.Column("receiver_mobile", sa.String(length=64), nullable=True),
        sa.Column("pay_amount", sa.Numeric(18, 4), nullable=True),
        sa.Column("buyer_paid_amount", sa.Numeric(18, 4), nullable=True),
        sa.Column("freight", sa.Numeric(18, 4), nullable=True),
        sa.Column("free_amount", sa.Numeric(18, 4), nullable=True),
        sa.Column("amount_status", sa.String(length=16), nullable=False),
        sa.Column("amount_issues", sa.JSON(), nullable=True),
        sa.Column("sales_staff_name", sa.String(length=64), nullable=True),
        sa.Column("sales_owner_id", sa.BigInteger(), nullable=True),
        sa.Column("customer_id", sa.BigInteger(), nullable=True),
        sa.Column("attribution_status", sa.String(length=16), nullable=False),
        sa.Column("attribution_basis", sa.String(length=32), nullable=True),
        sa.Column("claimed_by", sa.BigInteger(), nullable=True),
        sa.Column("claimed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("raw", sa.JSON(), nullable=True),
        sa.Column("raw_digest", sa.String(length=64), nullable=True),
        sa.Column("jst_modified", sa.DateTime(timezone=True), nullable=True),
        sa.Column("jst_ts", sa.BigInteger(), nullable=True),
        sa.Column("creator_name", sa.String(length=64), nullable=True),
        sa.Column("first_seen_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("collected_count", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["sales_owner_id"], ["users.id"]),
        sa.ForeignKeyConstraint(["customer_id"], ["customers.id"]),
        sa.ForeignKeyConstraint(["claimed_by"], ["users.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("io_id"),
    )
    op.create_index("ix_jst_shipments_io_id", "jst_shipments", ["io_id"])
    op.create_index("ix_jst_shipments_so_id", "jst_shipments", ["so_id"])
    op.create_index("ix_jst_shipments_shop_id", "jst_shipments", ["shop_id"])
    op.create_index("ix_jst_shipments_io_date", "jst_shipments", ["io_date"])
    op.create_index("ix_jst_shipments_drp_co_id_from", "jst_shipments", ["drp_co_id_from"])
    op.create_index("ix_jst_shipments_buyer_id", "jst_shipments", ["buyer_id"])
    op.create_index("ix_jst_shipments_amount_status", "jst_shipments", ["amount_status"])
    op.create_index("ix_jst_shipments_sales_staff_name", "jst_shipments", ["sales_staff_name"])
    op.create_index("ix_jst_shipments_sales_owner_id", "jst_shipments", ["sales_owner_id"])
    op.create_index("ix_jst_shipments_customer_id", "jst_shipments", ["customer_id"])
    op.create_index("ix_jst_shipments_attribution_status", "jst_shipments", ["attribution_status"])
    op.create_index("ix_jst_shipments_buyer_key", "jst_shipments", ["shop_id", "buyer_id"])

    op.create_table(
        "jst_shipment_items",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("shipment_id", sa.BigInteger(), nullable=False),
        sa.Column("ioi_id", sa.BigInteger(), nullable=False),
        sa.Column("sku_id", sa.String(length=64), nullable=True),
        sa.Column("name", sa.String(length=256), nullable=True),
        sa.Column("qty", sa.Numeric(18, 4), nullable=True),
        sa.Column("sale_price", sa.Numeric(18, 4), nullable=True),
        sa.Column("sale_amount", sa.Numeric(18, 4), nullable=True),
        sa.Column("buyer_paid_amount", sa.Numeric(18, 4), nullable=True),
        sa.Column("line_ok", sa.Boolean(), nullable=True),
        sa.ForeignKeyConstraint(["shipment_id"], ["jst_shipments.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("ioi_id"),
    )
    op.create_index("ix_jst_shipment_items_shipment_id", "jst_shipment_items", ["shipment_id"])
    op.create_index("ix_jst_shipment_items_sku_id", "jst_shipment_items", ["sku_id"])

    op.create_table(
        "jst_buyer_links",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("shop_id", sa.String(length=32), nullable=False),
        sa.Column("buyer_id", sa.String(length=64), nullable=False),
        sa.Column("buyer_name", sa.String(length=128), nullable=True),
        sa.Column("customer_id", sa.BigInteger(), nullable=False),
        sa.Column("confirmed_by", sa.BigInteger(), nullable=True),
        sa.Column("confirmed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["customer_id"], ["customers.id"]),
        sa.ForeignKeyConstraint(["confirmed_by"], ["users.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("shop_id", "buyer_id", name="uq_jst_buyer_links_shop_buyer"),
    )
    op.create_index("ix_jst_buyer_links_customer_id", "jst_buyer_links", ["customer_id"])

    op.create_table(
        "jst_drp_links",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("drp_co_id", sa.String(length=32), nullable=False),
        sa.Column("drp_name", sa.String(length=128), nullable=True),
        sa.Column("customer_id", sa.BigInteger(), nullable=False),
        sa.Column("confirmed_by", sa.BigInteger(), nullable=True),
        sa.Column("confirmed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["customer_id"], ["customers.id"]),
        sa.ForeignKeyConstraint(["confirmed_by"], ["users.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("drp_co_id"),
    )
    op.create_index("ix_jst_drp_links_customer_id", "jst_drp_links", ["customer_id"])


def downgrade() -> None:
    op.drop_table("jst_drp_links")
    op.drop_table("jst_buyer_links")
    op.drop_table("jst_shipment_items")
    op.drop_table("jst_shipments")