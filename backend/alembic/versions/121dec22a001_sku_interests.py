"""Keep rolling SKU interest for recommended ordering."""
from alembic import op
import sqlalchemy as sa

revision = "121dec22a001"
down_revision = "121dec20a002"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "sku_interests",
        sa.Column("sku_id", sa.BigInteger(), sa.ForeignKey("skus.id"), primary_key=True),
        sa.Column("employee_id", sa.BigInteger(), primary_key=True),
        sa.Column("seen_at", sa.DateTime(timezone=True), primary_key=True),
    )
    op.create_index("ix_sku_interests_seen", "sku_interests", ["seen_at"])


def downgrade():
    op.drop_table("sku_interests")
