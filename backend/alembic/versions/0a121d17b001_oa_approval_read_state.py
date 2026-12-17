"""Shared encrypted authorization state for employee OA approval reads."""

from alembic import op
import sqlalchemy as sa


revision = "0a121d17b001"
down_revision = "0a121d17a001"
branch_labels = depends_on = None


def upgrade():
    op.create_table(
        "oa_approval_read_states",
        sa.Column("sid", sa.String(64), sa.ForeignKey("login_sessions.sid", ondelete="CASCADE"),
                  primary_key=True),
        sa.Column("flow_ref", sa.String(64)),
        sa.Column("flow_payload", sa.Text()),
        sa.Column("flow_expires_at", sa.DateTime(timezone=True)),
        sa.Column("grant_payload", sa.Text()),
        sa.Column("grant_expires_at", sa.DateTime(timezone=True)),
    )
    op.create_index("ix_oa_approval_read_state_flow", "oa_approval_read_states", ["flow_ref"], unique=True)
    op.create_index("ix_oa_approval_read_state_expiry", "oa_approval_read_states",
                    ["flow_expires_at", "grant_expires_at"])


def downgrade():
    op.drop_table("oa_approval_read_states")
