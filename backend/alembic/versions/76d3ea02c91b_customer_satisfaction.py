"""Add customer satisfaction links and responses."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "76d3ea02c91b"
down_revision = "f3a7c9d1e2b4"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "satisfaction_links",
        sa.Column("salesperson_id", sa.BigInteger(), sa.ForeignKey("users.id"), primary_key=True),
        sa.Column("token", sa.Uuid(), nullable=False, unique=True),
    )
    op.create_table(
        "satisfaction_responses",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("salesperson_id", sa.BigInteger(), sa.ForeignKey("users.id"), primary_key=True),
        sa.Column("salesperson_name", sa.String(64), nullable=False),
        sa.Column("template_version", sa.SmallInteger(), nullable=False),
        sa.Column("score_tenths", sa.SmallInteger(), nullable=False),
        sa.Column("answers", sa.JSON().with_variant(postgresql.JSONB(), "postgresql"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index("ix_satisfaction_responses_created_at", "satisfaction_responses", ["created_at"])
    op.create_index(
        "ix_satisfaction_responses_salesperson_date", "satisfaction_responses", ["salesperson_id", "created_at"],
    )


def downgrade():
    op.drop_table("satisfaction_responses")
    op.drop_table("satisfaction_links")
