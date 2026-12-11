"""把「自动归属但没有客户」的出货单改回未归属。

旧写法只要认出业务员就把 attribution_status 写成 auto，不管客户有没有挂上，
生产上积了一批 auto + customer_id 为空 的单；这些单进不了「已自动归属」的统计意义，
也会让按状态找单的口径和按客户找单的口径对不上。
"""

from alembic import op

revision = "a8d3f1c6b2e7"
down_revision = "f4b5c6d7e8f9"
branch_labels = None
depends_on = None


def upgrade():
    # 只动「auto 且客户为空」的行：人工认领（claimed）不碰，已挂客户的不碰。
    op.execute("""
        UPDATE jst_shipments
        SET attribution_status = 'unattributed',
            attribution_basis = NULL
        WHERE attribution_status = 'auto'
          AND customer_id IS NULL
    """)


def downgrade():
    # 数据修正不可逆：无法区分原本是 auto 还是 unattributed，回退时保持现状。
    pass