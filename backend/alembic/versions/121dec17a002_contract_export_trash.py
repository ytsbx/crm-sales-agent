"""Allow reversible removal of exported contract records."""
from alembic import op
import sqlalchemy as sa

revision = "121dec17a002"
down_revision = "121dec17a001"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("contract_exports", sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True))


def downgrade():
    op.drop_column("contract_exports", "deleted_at")
