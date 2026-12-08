"""聚水潭字段级人工维护标记与通用资料待确认。

Revision ID: a9c4e2f7b1d8
Revises: b7c3d9e1a4f2
Create Date: 2026-12-07
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision = "a9c4e2f7b1d8"
down_revision = "b7c3d9e1a4f2"
branch_labels = None
depends_on = None

JSONType = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")


def upgrade() -> None:
    op.add_column("products", sa.Column("manual_fields", JSONType, nullable=True))
    op.add_column("skus", sa.Column("manual_fields", JSONType, nullable=True))

    op.add_column(
        "product_name_changes",
        sa.Column("field_name", sa.String(length=64), nullable=False, server_default="name"),
    )
    op.add_column("product_name_changes", sa.Column("local_value", JSONType, nullable=True))
    op.add_column("product_name_changes", sa.Column("external_value", JSONType, nullable=True))
    op.execute(
        """
        UPDATE product_name_changes
        SET local_value = to_jsonb(local_name),
            external_value = to_jsonb(external_name)
        WHERE local_value IS NULL AND external_value IS NULL
        """
    )

    op.drop_index("uq_product_name_change_pending", table_name="product_name_changes")
    op.create_index(
        "uq_product_name_change_pending",
        "product_name_changes",
        ["entity_type", "entity_id", "field_name"],
        unique=True,
        postgresql_where=sa.text("status = 'pending'"),
    )


def downgrade() -> None:
    op.drop_index("uq_product_name_change_pending", table_name="product_name_changes")
    op.create_index(
        "uq_product_name_change_pending",
        "product_name_changes",
        ["entity_type", "entity_id"],
        unique=True,
        postgresql_where=sa.text("status = 'pending'"),
    )
    op.drop_column("product_name_changes", "external_value")
    op.drop_column("product_name_changes", "local_value")
    op.drop_column("product_name_changes", "field_name")
    op.drop_column("skus", "manual_fields")
    op.drop_column("products", "manual_fields")
