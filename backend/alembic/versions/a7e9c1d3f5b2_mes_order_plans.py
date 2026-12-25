"""MES 待确认队列、原行份额与审批报文快照。

Revision ID: a7e9c1d3f5b2
Revises: 121dec23a001
"""

from alembic import op
import sqlalchemy as sa

revision = "a7e9c1d3f5b2"
down_revision = "121dec23a001"
branch_labels = depends_on = None


def upgrade():
    op.create_table(
        "mes_order_plans",
        sa.Column("id", sa.BigInteger, primary_key=True, autoincrement=True),
        sa.Column("jst_order_id", sa.BigInteger, nullable=False),
        sa.Column("quote_id", sa.BigInteger, nullable=False),
        sa.Column("quote_version_id", sa.BigInteger, nullable=False),
        sa.Column("order_no", sa.String(64), nullable=False),
        sa.Column("status", sa.String(24), nullable=False, server_default="pending"),
        sa.Column("receiving_factory", sa.String(128), nullable=False),
        sa.Column("promised_date", sa.Date, nullable=True),
        sa.Column("submitted_by", sa.BigInteger, nullable=True),
        sa.Column("submitted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("approved_by", sa.BigInteger, nullable=True),
        sa.Column("approved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("decision_remark", sa.Text, nullable=True),
        sa.Column("request_payload", sa.JSON, nullable=True),
        sa.Column("request_bytes", sa.LargeBinary, nullable=True),
        sa.Column("request_digest", sa.String(64), nullable=True),
        sa.Column("pushed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint("jst_order_id", name="uq_mes_order_plans_jst_order"),
    )
    op.create_index("ix_mes_order_plans_status", "mes_order_plans", ["status"])
    op.create_index("ix_mes_order_plans_order_no", "mes_order_plans", ["order_no"])

    op.create_table(
        "mes_order_shares",
        sa.Column("id", sa.BigInteger, primary_key=True, autoincrement=True),
        sa.Column("plan_id", sa.BigInteger, sa.ForeignKey("mes_order_plans.id"), nullable=False),
        sa.Column("quote_item_id", sa.BigInteger, nullable=False),
        sa.Column("line_no", sa.BigInteger, nullable=False),
        sa.Column("sku_code", sa.String(64), nullable=False),
        sa.Column("sku_name", sa.String(200), nullable=True),
        sa.Column("unit", sa.String(16), nullable=False),
        sa.Column("effective_qty", sa.Numeric(16, 4), nullable=False),
        sa.Column("external_qty", sa.Numeric(16, 4), nullable=False, server_default="0"),
        sa.Column("factory_qty", sa.Numeric(16, 4), nullable=False, server_default="0"),
        sa.Column("unassigned_qty", sa.Numeric(16, 4), nullable=False, server_default="0"),
        sa.Column("factory_stock_qty", sa.Numeric(16, 4), nullable=False, server_default="0"),
        sa.Column("factory_production_qty", sa.Numeric(16, 4), nullable=False, server_default="0"),
        sa.UniqueConstraint("plan_id", "quote_item_id", name="uq_mes_order_shares_plan_item"),
        sa.UniqueConstraint("plan_id", "line_no", name="uq_mes_order_shares_plan_line"),
    )
    op.create_index("ix_mes_order_shares_plan", "mes_order_shares", ["plan_id"])


def downgrade():
    op.drop_index("ix_mes_order_shares_plan", table_name="mes_order_shares")
    op.drop_table("mes_order_shares")
    op.drop_index("ix_mes_order_plans_order_no", table_name="mes_order_plans")
    op.drop_index("ix_mes_order_plans_status", table_name="mes_order_plans")
    op.drop_table("mes_order_plans")