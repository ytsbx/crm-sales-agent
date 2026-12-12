"""保存客户约定运费和包邮规则。

Revision ID: 91ddbc09a6b4
Revises: c2d3e4f5a6b7
"""

from alembic import op
import sqlalchemy as sa

revision = "91ddbc09a6b4"
down_revision = "c2d3e4f5a6b7"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("customers", sa.Column("freight_terms", sa.String(length=100), nullable=True))


def downgrade() -> None:
    op.drop_column("customers", "freight_terms")
