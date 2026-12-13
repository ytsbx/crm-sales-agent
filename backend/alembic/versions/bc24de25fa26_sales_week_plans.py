"""销售目标口径标记、主管审核周计划。"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "bc24de25fa26"
down_revision = "ab13cd14ef15"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("sales_targets", sa.Column("assess_basis", sa.String(32), nullable=False, server_default="legacy_received"))
    op.create_table("sales_week_plans",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("owner_id", sa.BigInteger(), nullable=False),
        sa.Column("week_start", sa.Date(), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("items", postgresql.JSONB(), nullable=False),
        sa.Column("target_snapshot", postgresql.JSONB(), nullable=False),
        sa.Column("history", postgresql.JSONB(), nullable=False),
        sa.Column("generation_note", sa.String(500)),
        sa.Column("review_note", sa.String(500)),
        sa.Column("created_by", sa.BigInteger(), nullable=False),
        sa.Column("reviewed_by", sa.BigInteger()),
        sa.Column("issued_at", sa.DateTime(timezone=True)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("owner_id", "week_start", name="uq_sales_week_plan_owner_week"))
    op.create_index("ix_sales_week_plans_owner_id", "sales_week_plans", ["owner_id"])
    op.create_index("ix_sales_week_plans_week_start", "sales_week_plans", ["week_start"])


def downgrade():
    op.drop_table("sales_week_plans")
    op.drop_column("sales_targets", "assess_basis")
