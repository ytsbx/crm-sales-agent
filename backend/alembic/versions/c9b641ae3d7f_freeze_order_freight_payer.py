"""Keep the selected freight payer on quotes and sales orders."""

import sqlalchemy as sa
from alembic import op

revision = "c9b641ae3d7f"
down_revision = "e8c4d2f9a6b1"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("quote_charges", sa.Column("freight_payer", sa.String(8), nullable=True))
    op.add_column("sales_orders", sa.Column("freight_payer", sa.String(8), nullable=True))


    # 原报价表单用已确认的运费金额区分两个选项。只有唯一且与订单金额相符的记录可沿用。
    op.execute("""
        UPDATE sales_orders
        SET freight_payer = (
            SELECT CASE WHEN COUNT(*) = 1
                AND MAX(logistics_confirmed_at) IS NOT NULL
                AND MAX(amount) = sales_orders.logistics_amount
                AND MAX(amount) >= 0
                THEN CASE WHEN MAX(amount) = 0 THEN 'company' ELSE 'customer' END
            END
            FROM quote_charges
            WHERE quote_version_id = sales_orders.quote_version_id
              AND LOWER(TRIM(charge_type)) = 'logistics'
              AND is_discount = FALSE
        )
        WHERE quote_version_id IS NOT NULL
    """)
    # 无可用报价时，从口径一致的历史实发批次沿用已经登记的承担方。
    op.execute("""
        UPDATE sales_orders
        SET freight_payer = (
            SELECT CASE
                WHEN COUNT(company_freight_amount) > 0 AND COUNT(customer_freight_amount) = 0 THEN 'company'
                WHEN COUNT(customer_freight_amount) > 0 AND COUNT(company_freight_amount) = 0 THEN 'customer'
            END
            FROM order_shipment_batches
            WHERE order_id = sales_orders.id AND status = 'shipped'
        )
        WHERE freight_payer IS NULL
    """)


def downgrade() -> None:
    op.drop_column("sales_orders", "freight_payer")
    op.drop_column("quote_charges", "freight_payer")
