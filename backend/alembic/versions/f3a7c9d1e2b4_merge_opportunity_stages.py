"""Merge opportunity stages into 6 fact-based ones (2026-12-03).

背景（主人拍板 A 口径）：8 个普通阶段里有 3 个在系统里没有任何事件支撑，
销售只能凭感觉贴标签，于是漏斗和停留时长都不可信：

  - 产品推荐：推荐动作不落库
  - 核价：内部算成本的中间态，报价单一出就结束
  - 待下单：客户口头答应，只在销售脑子里

合并成 6 个，其中 4 个由系统事实自动推进（新需求 → 需求已确认 → 报价已发出
→ 样品已寄出），只剩「谈判中」是人工：

  new_inquiry   新需求    建商机自动
  need_confirm  需求确认   录入需求明细 / 复购带明细自动
  quoted        已报价    报价正式发送自动（原有规则）
  sample        已寄样     样品登记寄出自动（本次新增）
  negotiation   谈判中      人工
  won           成交        确认成交出口

被合并的阶段**停用而不删除**：`opportunity_stage_history` 与审计日志里仍有
历史引用，删了名字就解析不出来；停用后新建/推进不再出现。

迁移同时把当前停在旧阶段的商机搬过去，并关闭它们未结束的停留记录、
补一条新的停留记录 —— 否则「这单在当前阶段停了几天」会从合并那天算偏。

Revision ID: f3a7c9d1e2b4
Revises: c9b641ae3d7f
"""

from alembic import op

revision = "f3a7c9d1e2b4"
down_revision = "c9b641ae3d7f"
branch_labels = None
depends_on = None


RENAMES = [
    ("new_inquiry", "新需求"),
    ("need_confirm", "需求确认"),
    ("quoted", "已报价"),
    ("sample", "已寄样"),
    ("negotiation", "谈判中"),
]

#: 旧阶段 -> 新阶段（按代码）
MERGES = [
    ("product_recommend", "need_confirm"),
    ("pricing", "need_confirm"),
    ("pending_order", "negotiation"),
]


def upgrade() -> None:
    for code, name in RENAMES:
        op.execute(
            f"UPDATE opportunity_stages SET name = '{name}' "
            f"WHERE code = '{code}' AND name <> '{name}'"
        )

    # 1) 关掉停在旧阶段商机的未结束停留记录（这段停留是真实的，照实结算）
    op.execute(
        """
        UPDATE opportunity_stage_history AS h
        SET left_at = now(),
            duration_seconds = GREATEST(
                0, EXTRACT(EPOCH FROM (now() - h.entered_at))::bigint
            )
        FROM opportunities AS o
        JOIN opportunity_stages AS s ON s.id = o.stage_id
        WHERE h.opportunity_id = o.id
          AND h.left_at IS NULL
          AND s.code IN ('product_recommend', 'pricing', 'pending_order')
        """
    )

    # 1b) 历史脏数据兜底：有些商机早年留下过多条未结束的停留记录（造数/旧 bug），
    # 只要指向待停用阶段，就一并按实结算 —— 否则这些记录永远"还在计时"，
    # 阶段停留统计会把它们算成当前停留（本地实测有 14 条这种残留）。
    op.execute(
        """
        UPDATE opportunity_stage_history AS h
        SET left_at = now(),
            duration_seconds = GREATEST(
                0, EXTRACT(EPOCH FROM (now() - h.entered_at))::bigint
            )
        WHERE h.left_at IS NULL
          AND h.to_stage_id IN (
              SELECT id FROM opportunity_stages
              WHERE code IN ('product_recommend', 'pricing', 'pending_order')
          )
        """
    )

    # 2) 补一条"合并后进入新阶段"的停留记录，接着往下统计
    op.execute(
        """
        INSERT INTO opportunity_stage_history
            (opportunity_id, from_stage_id, to_stage_id, operator_id, remark, entered_at)
        SELECT o.id, o.stage_id, t.id, NULL, '阶段合并（2026-12-03 自动）', now()
        FROM opportunities AS o
        JOIN opportunity_stages AS s ON s.id = o.stage_id
        JOIN opportunity_stages AS t
          ON t.code = CASE s.code
                        WHEN 'product_recommend' THEN 'need_confirm'
                        WHEN 'pricing' THEN 'need_confirm'
                        WHEN 'pending_order' THEN 'negotiation'
                      END
        WHERE s.code IN ('product_recommend', 'pricing', 'pending_order')
        """
    )

    # 3) 商机落到新阶段
    for old_code, new_code in MERGES:
        op.execute(
            f"""
            UPDATE opportunities AS o
            SET stage_id = (SELECT id FROM opportunity_stages WHERE code = '{new_code}')
            FROM opportunity_stages AS s
            WHERE s.id = o.stage_id AND s.code = '{old_code}'
            """
        )

    # 4) 停用被合并的阶段（保留行，历史与审计仍可解析名称）
    op.execute(
        "UPDATE opportunity_stages SET status = 'inactive' "
        "WHERE code IN ('product_recommend', 'pricing', 'pending_order')"
    )

    # 5) 重排顺序；停用阶段的序号放到后面，避免和启用阶段抢位
    order = [
        ("new_inquiry", 1),
        ("need_confirm", 2),
        ("quoted", 3),
        ("sample", 4),
        ("negotiation", 5),
        ("won", 6),
        ("product_recommend", 7),
        ("pricing", 8),
        ("pending_order", 9),
    ]
    for code, seq in order:
        op.execute(f"UPDATE opportunity_stages SET sequence = {seq} WHERE code = '{code}'")


def downgrade() -> None:
    """只回滚字典，不回滚商机归属（合并前的阶段已经分不出来是哪一条）。"""
    op.execute(
        "UPDATE opportunity_stages SET status = 'active' "
        "WHERE code IN ('product_recommend', 'pricing', 'pending_order')"
    )
    old = [
        ("new_inquiry", "新询盘", 1),
        ("need_confirm", "需求确认", 2),
        ("product_recommend", "产品推荐", 3),
        ("pricing", "核价", 4),
        ("quoted", "已报价", 5),
        ("sample", "样品", 6),
        ("negotiation", "商务谈判", 7),
        ("pending_order", "待下单", 8),
        ("won", "成交", 9),
    ]
    for code, name, seq in old:
        op.execute(
            f"UPDATE opportunity_stages SET name = '{name}', sequence = {seq} "
            f"WHERE code = '{code}'"
        )
