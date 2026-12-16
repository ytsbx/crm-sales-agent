"""CRM OA V1.2.1 local identity, approval evidence and task outbox."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision = "0a121d15b001"
down_revision = "b417dcd1a681"
branch_labels = depends_on = None


def upgrade():
    op.add_column("login_sessions", sa.Column("oa_identity", JSONB()))
    op.add_column("oa_instances", sa.Column("oa_evidence", JSONB()))
    op.create_table(
        "oa_task_events",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column("task_id", sa.BigInteger(), nullable=False),
        sa.Column("revision", sa.BigInteger(), nullable=False),
        sa.Column("body", JSONB(), nullable=False),
        sa.Column("state", sa.String(32), nullable=False),
        sa.Column("receipt", JSONB()),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )
    op.create_index("uq_oa_task_revision", "oa_task_events", ["task_id", "revision"], unique=True)
    op.create_index("ix_oa_task_delivery", "oa_task_events", ["state", "updated_at"])


def downgrade():
    op.drop_table("oa_task_events")
    op.drop_column("oa_instances", "oa_evidence")
    op.drop_column("login_sessions", "oa_identity")
