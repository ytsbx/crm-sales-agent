"""Immutable CRM cost estimates and their component snapshots."""
from alembic import op
import sqlalchemy as sa

revision = "0a121d16c001"
down_revision = "0a121d15b001"
branch_labels = depends_on = None


def upgrade():
    op.create_table(
        "costing_sheets",
        sa.Column("sheet_key", sa.String(80), primary_key=True),
        sa.Column("revision", sa.Integer(), primary_key=True),
        sa.Column("created_by", sa.BigInteger(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("payload", sa.JSON(), nullable=False),
    )
    op.create_table(
        "costing_sheet_items",
        sa.Column("sheet_key", sa.String(80), primary_key=True),
        sa.Column("revision", sa.Integer(), primary_key=True),
        sa.Column("position", sa.Integer(), primary_key=True),
        sa.Column("line", sa.JSON(), nullable=False),
        sa.ForeignKeyConstraint(["sheet_key", "revision"],
                                ["costing_sheets.sheet_key", "costing_sheets.revision"]),
    )


def downgrade():
    op.drop_table("costing_sheet_items")
    op.drop_table("costing_sheets")
