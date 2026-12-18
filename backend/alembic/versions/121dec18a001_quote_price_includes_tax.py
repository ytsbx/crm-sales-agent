"""Remember the price basis per quote version."""
from alembic import op
import sqlalchemy as sa

revision = "121dec18a001"
down_revision = "0a121d17d001"
branch_labels = depends_on = None


def upgrade():
    op.add_column("quote_versions", sa.Column("price_includes_tax", sa.Boolean(), nullable=False, server_default=sa.false()))


def downgrade():
    op.drop_column("quote_versions", "price_includes_tax")
