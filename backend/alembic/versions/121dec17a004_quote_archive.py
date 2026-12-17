"""Independent quote list archive state."""
import sqlalchemy as sa
from alembic import op

revision = "121dec17a004"
down_revision = "121dec17a003"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("quotes", sa.Column("archived", sa.Boolean(), nullable=True))
    op.add_column("quotes", sa.Column("archive_reason", sa.Text(), nullable=True))


def downgrade():
    op.drop_column("quotes", "archive_reason")
    op.drop_column("quotes", "archived")
