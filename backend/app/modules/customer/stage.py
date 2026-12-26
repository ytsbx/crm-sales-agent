"""客户列表展示当前最深阶段，顶部按独立业务记录筛选，同一客户可同时命中多项。"""

from datetime import timedelta

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.core.draft_visibility import draft_scope, private_draft
from app.core.data_scope import scoped_owner_ids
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


def customer_stages(order_count: int, sample_count: int, quote_count: int) -> tuple[str, ...]:
    matches = []
    if quote_count:
        matches.append(STAGE_QUOTE)
    if sample_count:
        matches.append(STAGE_SAMPLE)
    if order_count >= 1:
        matches.append(STAGE_FIRST_ORDER)
    if order_count >= REPEAT_ORDER_THRESHOLD:
        matches.append(STAGE_REPEAT)
    if order_count >= STABLE_ORDER_THRESHOLD:
        matches.append(STAGE_STABLE)
    return tuple(matches) or (STAGE_UNDERSTANDING,)


def derive_stage(order_count: int, sample_count: int, quote_count: int) -> str:
    return customer_stages(order_count, sample_count, quote_count)[-1]


async def stage_counts_map(
    session: AsyncSession, customer_ids: list[int], user=None, *, history: dict[int, int] | None = None,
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
        history=history,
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

    # Keep public progress facts. Additional records follow the quote center's draft visibility.
    visible = or_(Quote.status.in_(("sent", "accepted")),
                  select(QuoteVersion.id).where(QuoteVersion.quote_id == Quote.id,
                                                QuoteVersion.sent_at.is_not(None)).exists())
    if user is not None and user.has("quote:view"):
        owners = await scoped_owner_ids(session, user)
        visible = or_(visible, draft_scope(Quote, user.id, Quote.owner_id.in_(owners) if owners is not None else None))
    quote_rows = await session.execute(
        select(Quote.customer_id, func.count())
        .where(Quote.customer_id.in_(customer_ids), Quote.deleted_at.is_(None), visible)
        .group_by(Quote.customer_id)
    )
    for cid, n in quote_rows:
        counts[cid][2] = int(n)

    return {cid: (v[0], v[1], v[2]) for cid, v in counts.items()}


def historical_orders_stmt(customer_ids, *columns):
    """客户档案与 AI 共享有效出库和原单关联条件，明细另收窄到订单权限。"""
    from app.modules.order.jst_order_store import JstOrder
    from app.modules.shipment.model import JstShipment
    from app.modules.shipment.service import VOID_STATUSES

    cancelled = (*VOID_STATUSES, "SentCancelled")
    # 与原单、拆单查询共用随快照更新的状态列，不逐单解码完整商品 JSON。
    status = JstOrder.q_status
    return (
        select(*columns).select_from(JstShipment)
        .outerjoin(JstOrder, JstOrder.order_id == JstShipment.o_id)
        .where(
            JstShipment.customer_id.in_(customer_ids) if customer_ids is not None else JstShipment.customer_id.is_not(None),
            JstShipment.o_id > 0,
            JstShipment.status.notin_(cancelled),
            or_(status.is_(None), status.not_in(cancelled)),
        )
    )


async def historical_order_counts_map(
    session: AsyncSession, customer_ids: list[int], *, since=None, history: dict[int, int] | None = None,
) -> dict[int, int]:
    """仅统计聚水潭有效原单。传入 history 时，同一次查询同时填充全部历史订单数。"""
    if not customer_ids:
        return {}
    from app.modules.order.jst_order_store import JstOrder, shipment_order_key
    from app.modules.shipment.model import JstShipment

    key = shipment_order_key()
    stmt = historical_orders_stmt(
        customer_ids, JstShipment.customer_id, func.count(key.distinct())
    ).group_by(JstShipment.customer_id)
    if since is not None:
        from app.modules.shipment.service import VOID_STATUSES

        cancelled = (*VOID_STATUSES, "SentCancelled")
        root = aliased(JstOrder)
        valid = or_(root.q_status.is_(None), root.q_status.not_in(cancelled))
        if history is not None:
            # 历史保留尚未取到原单快照的出库记录。仅近一年计数要求原单有效且时间达标。
            stmt = stmt.outerjoin(root, root.order_id == key).add_columns(
                func.count(key.distinct()).filter(root.ordered_at >= since, valid)
            )
            recent = {}
            for cid, total, count in await session.execute(stmt):
                history[int(cid)] = int(total)
                if count:
                    recent[int(cid)] = int(count)
            return recent
        stmt = stmt.join(root, root.order_id == key).where(root.ordered_at >= since, valid)
    counts = {int(cid): int(count) for cid, count in await session.execute(stmt)}
    if history is not None:
        history.update(counts)
    return counts


async def current_opportunity_counts_map(
    session: AsyncSession, customer_ids: list[int]
) -> dict[int, int]:
    """旧响应字段兼容：商机已停用，不再作为当前工作量。"""
    return {cid: 0 for cid in customer_ids}


async def stage_distribution(
    session: AsyncSession, customer_ids: list[int], user=None
) -> list[dict]:
    """六阶段分布统计：[{stage, label, count}]，顺序从了解到稳定复购。"""
    from collections import Counter

    counts = await stage_counts_map(session, customer_ids, user)
    dist = Counter(stage for v in counts.values() for stage in customer_stages(*v))
    return [
        {"stage": stage, "label": label, "count": dist.get(stage, 0), "total": len(counts)}
        for stage, label in STAGE_LABELS.items()
    ]
