"""分销核价须由业务员明确选择报价版本。"""
import sqlalchemy as sa
from alembic import op

revision = "121dec19a001"
down_revision = "121dec18a002"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("quote_versions", sa.Column(
        "distribution_pricing", sa.Boolean(), nullable=False, server_default=sa.false()))


def downgrade():
    op.drop_column("quote_versions", "distribution_pricing")
