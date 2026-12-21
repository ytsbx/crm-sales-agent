"""Add SKU overview categories without changing existing assignments."""
from alembic import op
import sqlalchemy as sa

revision = "121dec20a002"
down_revision = "121dec20a001"
branch_labels = depends_on = None


def upgrade():
    for n, (code, label) in enumerate([
        ("folding_bath", "折叠浴桶"), ("outdoor_pool", "户外泳池"), ("kids_toys", "儿童玩具"),
        ("outdoor_sports", "运动户外"), ("pet_supplies", "宠物用品"),
        ("daily_goods", "日用百货"), ("accessories", "配件"),
    ], 1):
        op.get_bind().execute(sa.text("""
            INSERT INTO dictionary_items (type, code, label, sort_no, enabled)
            SELECT 'product_category', :code, CAST(:label AS VARCHAR), :n, true
            WHERE NOT EXISTS (SELECT 1 FROM dictionary_items WHERE type='product_category' AND label=CAST(:label AS VARCHAR))
            ON CONFLICT (type, code) DO NOTHING
        """), dict(code=code, label=label, n=n))


def downgrade():
    # User-maintained dictionary entries may already be referenced by products.
    pass
