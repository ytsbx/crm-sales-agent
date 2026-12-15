"""客户阶段自动推导（领导六阶段口径）：字段是**算出来的**，不是让人填的。

设计原则（需求对齐时定下的）：
- 阶段 = 该客户目前推进到的最深处，由客观事实（订单/打样/报价的数量）推导；
- 规则集中在 `derive_stage` 一个纯函数里，列表/分布统计共用同一份，不会漂移；
- 阈值想调（比如"3 单才算稳定复购"）只改下面两个常量；
- 客户身上的阶段永远不在表单里出现——满足"不要重复做同一件事"的验收标准。

事实口径：
- 订单：已关联的有效聚水潭原单，分批和拆单按原单去重。
- 稳定复购：只看最近 12 个月，按原单下单时间判断。
- 打样：sample_requests.status != rejected（被驳回的打样不算推进）
- 报价：未删除，且有正式发送/客户接受事实；草稿与内部审批不算对客报价

六阶段从浅到深：了解 → 报价 → 打样 → 首单 → 返单 → 稳定复购。
"""

from datetime import timedelta

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.core.draft_visibility import private_draft
from app.core.timebase import now_business

STAGE_UNDERSTANDING = "understanding"
STAGE_QUOTE = "quote"
STAGE_SAMPLE = "sample"
STAGE_FIRST_ORDER = "first_order"
STAGE_REPEAT = "repeat"
STAGE_STABLE = "stable"

#: 从浅到深，分布统计按这个顺序输出
STAGE_LABELS: dict[str, str] = {
    STAGE_UNDERSTANDING: "了解",
    STAGE_QUOTE: "报价",
    STAGE_SAMPLE: "打样",
    STAGE_FIRST_ORDER: "首单",
    STAGE_REPEAT: "返单",
    STAGE_STABLE: "稳定复购",
}

#: 第 2 单算"返单"，第 3 单起算"稳定复购"——业务口径变了改这里
REPEAT_ORDER_THRESHOLD = 2
STABLE_ORDER_THRESHOLD = 3
REPURCHASE_LOOKBACK_DAYS = 365


def derive_stage(order_count: int, sample_count: int, quote_count: int) -> str:
    """由事实数量推导客户阶段。纯函数，不查库。"""
    if order_count >= STABLE_ORDER_THRESHOLD:
        return STAGE_STABLE
    if order_count >= REPEAT_ORDER_THRESHOLD:
        return STAGE_REPEAT
    if order_count >= 1:
        return STAGE_FIRST_ORDER
    if sample_count >= 1:
        return STAGE_SAMPLE
    if quote_count >= 1:
        return STAGE_QUOTE
    return STAGE_UNDERSTANDING


async def stage_counts_map(
    session: AsyncSession, customer_ids: list[int]
) -> dict[int, tuple[int, int, int]]:
    """一批客户的三项事实计数（订单/打样/报价），返回 {customer_id: (单, 样, 报)}。

    三条分组查询代替逐客户子查询：列表页一页 20 个客户也只花 3 条 SQL。
    """
    if not customer_ids:
        return {}

    from app.modules.quote.model import Quote, QuoteVersion
    from app.modules.sample.model import SampleRequest

    counts: dict[int, list[int]] = {cid: [0, 0, 0] for cid in customer_ids}

    # 按聚水潭原订单下单时间计入近一年，分批、拆单仅算一次。
    recent = await historical_order_counts_map(
        session, customer_ids, since=now_business() - timedelta(days=REPURCHASE_LOOKBACK_DAYS),
    )
    for cid, count in recent.items():
        counts[cid][0] = count

    sample_rows = await session.execute(
        select(SampleRequest.customer_id, func.count())
        .where(
            ~private_draft(SampleRequest),
            SampleRequest.customer_id.in_(customer_ids),
            SampleRequest.status != "rejected",
            # 已软删的不算数（2026-10-15 加软删）：那张单已经被当作没建过
            SampleRequest.deleted_at.is_(None),
        )
        .group_by(SampleRequest.customer_id)
    )
    for cid, n in sample_rows:
        counts[cid][1] = int(n)

    quote_rows = await session.execute(
        select(Quote.customer_id, func.count())
        .where(
            Quote.customer_id.in_(customer_ids),
            Quote.deleted_at.is_(None),
            or_(Quote.status.in_(("sent", "accepted")),
                select(QuoteVersion.id).where(QuoteVersion.quote_id == Quote.id,
                                              QuoteVersion.sent_at.is_not(None)).exists()),
        )
        .group_by(Quote.customer_id)
    )
    for cid, n in quote_rows:
        counts[cid][2] = int(n)

    return {cid: (v[0], v[1], v[2]) for cid, v in counts.items()}


async def historical_order_counts_map(
    session: AsyncSession, customer_ids: list[int], *, since=None
) -> dict[int, int]:
    """仅统计聚水潭有效原单。未提供起始日时包含仍缺原单快照的已关联记录。"""
    if not customer_ids:
        return {}
    from app.modules.order.jst_order_store import JstOrder, shipment_order_key
    from app.modules.shipment.model import JstShipment
    from app.modules.shipment.service import VOID_STATUSES

    cancelled = (*VOID_STATUSES, "SentCancelled")
    key = shipment_order_key()
    status = JstOrder.payload["status"].as_string()
    root = aliased(JstOrder)
    stmt = (
        select(JstShipment.customer_id, func.count(key.distinct()))
        .outerjoin(JstOrder, JstOrder.order_id == JstShipment.o_id)
        .where(
            JstShipment.customer_id.in_(customer_ids),
            JstShipment.o_id > 0,
            JstShipment.status.notin_(cancelled),
            or_(status.is_(None), status.not_in(cancelled)),
        )
        .group_by(JstShipment.customer_id)
    )
    if since is not None:
        root_status = root.payload["status"].as_string()
        stmt = stmt.join(root, root.order_id == key).where(
            root.ordered_at >= since, or_(root_status.is_(None), root_status.not_in(cancelled)))
    return {int(cid): int(count) for cid, count in await session.execute(stmt)}


async def current_opportunity_counts_map(
    session: AsyncSession, customer_ids: list[int]
) -> dict[int, int]:
    """旧响应字段兼容：商机已停用，不再作为当前工作量。"""
    return {cid: 0 for cid in customer_ids}


async def stage_distribution(
    session: AsyncSession, customer_ids: list[int]
) -> list[dict]:
    """六阶段分布统计：[{stage, label, count}]，顺序从了解到稳定复购。"""
    from collections import Counter

    counts = await stage_counts_map(session, customer_ids)
    dist = Counter(derive_stage(*v) for v in counts.values())
    return [
        {"stage": stage, "label": label, "count": dist.get(stage, 0)}
        for stage, label in STAGE_LABELS.items()
    ]
