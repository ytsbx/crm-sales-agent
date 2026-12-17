"""Add an archive timestamp independent of the sample workflow."""

import sqlalchemy as sa
from alembic import op

revision = "121dec17a005"
down_revision = "121dec17a004"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("sample_requests", sa.Column("archived_at", sa.DateTime(timezone=True), nullable=True))


def downgrade():
    op.drop_column("sample_requests", "archived_at")
