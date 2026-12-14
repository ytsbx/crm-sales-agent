"""Store the upstream SKU remark separately from product remarks."""

import sqlalchemy as sa
from alembic import op


revision = "cd35ef36ab37"
down_revision = "bc24de25fa26"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("skus", sa.Column("jst_remark", sa.Text(), nullable=True))


def downgrade():
    op.drop_column("skus", "jst_remark")
