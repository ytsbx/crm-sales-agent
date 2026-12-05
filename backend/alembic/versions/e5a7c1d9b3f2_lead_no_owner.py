"""线索中心去掉负责人，只保留跟进人

Revision ID: e5a7c1d9b3f2
Revises: d4f1a7c2e9b5
Create Date: 2026-12-05

2026-12-05 主人口径：线索不设「负责人」，一条线索归谁只看 `lead_followers`。
本迁移做三件事：
1. 历史上只写了 `leads.owner_id` 没写跟进人的线索，把负责人补成跟进人；
2. 清空所有 `leads.owner_id`（列保留，兼容旧代码/回滚，不再写值）；
3. 状态对齐：有待跟进人的从 pending/assigned 改成 following；
   没有任何跟进人的 assigned 退回 pending（进公海）。
"""

from alembic import op

revision = "e5a7c1d9b3f2"
down_revision = "d4f1a7c2e9b5"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # 1) 负责人补成跟进人（已有有效跟进关系的不重复）
    op.execute(
        """
        INSERT INTO lead_followers (lead_id, user_id, source, created_by, created_at)
        SELECT l.id, l.owner_id, 'legacy_owner', l.owner_id, now()
        FROM leads l
        WHERE l.owner_id IS NOT NULL
          AND NOT EXISTS (
              SELECT 1 FROM lead_followers f
              WHERE f.lead_id = l.id
                AND f.user_id = l.owner_id
                AND f.deleted_at IS NULL
          )
        """
    )

    # 2) 不再有负责人
    op.execute("UPDATE leads SET owner_id = NULL WHERE owner_id IS NOT NULL")

    # 3) 状态与跟进人对齐
    op.execute(
        """
        UPDATE leads l
        SET status = 'following'
        WHERE l.status IN ('pending', 'assigned')
          AND EXISTS (
              SELECT 1 FROM lead_followers f
              WHERE f.lead_id = l.id AND f.deleted_at IS NULL
          )
        """
    )
    op.execute(
        """
        UPDATE leads l
        SET status = 'pending'
        WHERE l.status = 'assigned'
          AND NOT EXISTS (
              SELECT 1 FROM lead_followers f
              WHERE f.lead_id = l.id AND f.deleted_at IS NULL
          )
        """
    )


def downgrade() -> None:
    # 回滚只能近似还原：把最早一名跟进人写回负责人。
    # 这是有损的 —— 原本就没有负责人、或多人跟进的线索无法精确还原。
    op.execute(
        """
        UPDATE leads l
        SET owner_id = (
            SELECT f.user_id FROM lead_followers f
            WHERE f.lead_id = l.id AND f.deleted_at IS NULL
            ORDER BY f.created_at, f.id
            LIMIT 1
        )
        WHERE l.owner_id IS NULL
          AND l.status = 'following'
          AND EXISTS (
              SELECT 1 FROM lead_followers f
              WHERE f.lead_id = l.id AND f.deleted_at IS NULL
          )
        """
    )
    op.execute("UPDATE leads SET status = 'assigned' WHERE owner_id IS NOT NULL")
