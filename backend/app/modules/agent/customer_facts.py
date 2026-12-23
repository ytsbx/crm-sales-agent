"""客户分析只读客户档案可见事实。总数与档案一致，明细另按业务员范围过滤。"""
from sqlalchemy import func, select

from app.core.data_scope import scoped_owner_ids
from app.core.draft_visibility import draft_scope
from app.core.timebase import to_business
from app.modules.customer.stage import historical_order_counts_map, historical_orders_stmt
from app.modules.followup.model import FollowUp
from app.modules.order.jst_order_read import assigned_orders_stmt
from app.modules.order.jst_order_store import JstOrder
from app.modules.quote.model import QUOTE_STATUS_LABEL, Quote, QuoteVersion
from app.modules.shipment.model import JstShipment, JstShipmentItem


async def order_history(session, customer_id, owners):
    counts = await historical_order_counts_map(session, [customer_id])
    total = counts.get(customer_id, 0)
    if not total:
        return 0, []
    # 缺原单快照仍计数，但不能拿出库单创建时间冒充下单时间。
    stmt = historical_orders_stmt(
        [customer_id], JstOrder.ordered_at, JstShipment.o_id
    ).where(JstOrder.ordered_at.is_not(None))
    if owners is not None:
        stmt = stmt.where(JstShipment.o_id.in_(assigned_orders_stmt(owners)))
    latest = (await session.execute(stmt.order_by(
        JstOrder.ordered_at.desc(), JstShipment.o_id.desc()
    ).limit(1))).first()
    if not latest:
        return total, []
    items = historical_orders_stmt([customer_id], JstShipmentItem.name).join(
        JstShipmentItem, JstShipmentItem.shipment_id == JstShipment.id
    ).where(JstShipment.o_id == latest.o_id, func.trim(JstShipmentItem.name) != "")
    names = (await session.scalars(items.distinct().order_by(JstShipmentItem.name).limit(3))).all()
    return total, [{"ordered_on": to_business(latest.ordered_at).date(), "products": names}]


async def visible_quotes(session, customer_id, user, owners):
    stmt = select(Quote, QuoteVersion.distribution_pricing).outerjoin(
        QuoteVersion, QuoteVersion.id == Quote.current_version_id
    ).where(Quote.customer_id == customer_id, Quote.deleted_at.is_(None), draft_scope(Quote, user.id))
    if owners is not None:
        stmt = stmt.where(Quote.owner_id.in_(owners))
    total = await session.scalar(select(func.count()).select_from(stmt.subquery()))
    rows = await session.execute(stmt.order_by(Quote.created_at.desc(), Quote.id.desc()).limit(5))
    return total, [
        {"quote_no": q.quote_no, "status": QUOTE_STATUS_LABEL.get(q.status, "状态待核实"),
         "valid_until": q.valid_until, "archived": q.in_archive, "distribution": distribution}
        for q, distribution in rows
    ]


async def customer_activity(session, user, customer_id):
    counts = dict.fromkeys(("orders", "quotes", "followups"))
    owners = await scoped_owner_ids(session, user)
    orders, quotes, followups = [], [], []

    def can(permission):
        return "admin" in user.roles or user.has(permission)

    if can("order:view"):
        counts["orders"], orders = await order_history(session, customer_id, owners)
    if can("quote:view"):
        counts["quotes"], quotes = await visible_quotes(session, customer_id, user, owners)
    if can("followup:view"):
        # 调用方已校验关联客户可见性。系统写入的过程记录不能算人工沟通。
        stmt = select(FollowUp).where(FollowUp.customer_id == customer_id, FollowUp.followup_type != "系统")
        counts["followups"] = await session.scalar(select(func.count()).select_from(stmt.subquery()))
        rows = await session.scalars(stmt.order_by(FollowUp.created_at.desc(), FollowUp.id.desc()).limit(5))
        followups = [{"created_at": r.created_at, "next_action": r.next_action, "planned_at": r.planned_at}
                     for r in rows]
    return {"counts": counts, "recent_orders": orders, "recent_quotes": quotes,
            "recent_followups": followups, "restricted": [k for k, v in counts.items() if v is None]}


def selectable_code(session, sku):
    """缺少覆盖字段沿用源编码，明确清空的编码在分页前排除。"""
    sqlite = session.get_bind().dialect.name == "sqlite"
    if sqlite:
        kind = func.json_type(sku.manual_fields, "$.crm_code")
    else:
        kind = func.jsonb_typeof(sku.manual_fields["crm_code"])
    return ((kind.is_(None) & (func.trim(sku.sku_code) != "")) |
            ((kind == ("text" if sqlite else "string"))
             & (func.trim(sku.manual_fields["crm_code"].as_string()) != "")))
