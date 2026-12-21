"""定制报价按明细保存履约商品，保留原报价快照。"""
from alembic import op
import sqlalchemy as sa

revision = "121dec20a001"
down_revision = "121dec19a001"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("quote_items", sa.Column("fulfillment_sku_id", sa.BigInteger(), nullable=True))
    op.add_column("quote_items", sa.Column("fulfillment_sku_code", sa.String(64), nullable=True))


def downgrade():
    op.drop_column("quote_items", "fulfillment_sku_code")
    op.drop_column("quote_items", "fulfillment_sku_id")
