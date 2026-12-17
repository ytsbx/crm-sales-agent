"""Remember officially removed OA IDs that may still exist in legacy OIDC settings."""

from alembic import op
import sqlalchemy as sa


revision = "0a121d17c001"
down_revision = "0a121d17b001"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table("oa_oidc_unbound_subjects", sa.Column("subject", sa.String(36), primary_key=True))
    op.execute(sa.text("""
        INSERT INTO oa_oidc_unbound_subjects (subject)
        SELECT DISTINCT before_data ->> 'oa_user_id'
        FROM audit_logs
        WHERE business_type = 'user' AND action = 'oa_account_binding'
          AND (before_data ->> 'oa_user_id') ~ '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$'
          AND (before_data ->> 'oa_user_id') IS DISTINCT FROM (after_data ->> 'oa_user_id')
    """))


def downgrade():
    op.drop_table("oa_oidc_unbound_subjects")
