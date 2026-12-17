"""Store versioned CRM results read by OA."""

from alembic import op
import sqlalchemy as sa

revision = "0a121d17a001"
down_revision = "0a121d16c001"
branch_labels = depends_on = None


def upgrade():
    op.create_table(
        "oa_result_history",
        sa.Column("stream", sa.String(64), primary_key=True),
        sa.Column("revision", sa.Integer(), primary_key=True),
        sa.Column("result_id", sa.String(140), unique=True, nullable=False),
        sa.Column("previous_id", sa.String(140)),
        sa.Column("payload", sa.Text(), nullable=False),
    )


def downgrade():
    op.drop_table("oa_result_history")
