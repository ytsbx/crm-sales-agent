"""Reconcile one in-app alert per administrator and original order episode."""
from datetime import UTC, datetime

from sqlalchemy import select

from app.modules.notification.model import Notification
from app.modules.notification.service import channel_settings, notify
from app.modules.order.jst_order_store import JstOrder, confirmed_outbound_filters, shipment_order_key
from app.modules.order.jst_paid import paid_value
from app.modules.shipment.model import JstShipment
from app.modules.user.model import Role, User, user_roles

EVENT = "jst_overpaid"


def difference(payload):
    if (payload.get("unsupported_currency") or payload.get("currency") not in (None, "CNY")
            or payload.get("is_split") or payload.get("original_order_id")
            or payload.get("status") in ("Cancelled", "SentCancelled", "Delete", "Merged")):
        return None
    paid = paid_value(payload.get("paid_amount"))
    due = paid_value(payload.get("amount"))
    return paid - due if paid is not None and due is not None else None


def payment_warning(payload):
    extra = difference(payload)
    if extra is not None and extra > 0:
        return f"聚水潭实付超过整单应付 ¥{extra:,.2f}，请核对订单和支付记录"
    return None


async def sync_overpayment_alerts(session):
    active = select(Notification).where(
        Notification.type == EVENT, Notification.business_type == "jst_order")
    pending = set((await session.scalars(active.with_only_columns(Notification.business_id))).all())
    roots = (select(shipment_order_key()).outerjoin(JstOrder, JstOrder.order_id == JstShipment.o_id)
             .where(*confirmed_outbound_filters()))
    p = JstOrder.payload
    # Only materialize amounts during the scan. Recheck under the original order lock.
    rows = await session.execute(select(JstOrder.order_id, p["amount"].as_string(),
                                        p["paid_amount"].as_string()).where(JstOrder.order_id.in_(roots)))
    for root, due, paid in rows:
        if (difference(dict(amount=due, paid_amount=paid)) or 0) > 0:
            pending.add(root)
    if not pending:
        return
    admins = (await session.scalars(select(User.id).join(user_roles, user_roles.c.user_id == User.id)
              .join(Role, Role.id == user_roles.c.role_id)
              .where(Role.code == "admin", Role.status == "active", User.status == "active").distinct())).all()
    settings = await channel_settings(session)
    for root in sorted(pending):
        payload = await session.scalar(select(p).where(JstOrder.order_id == root).with_for_update())
        delta = difference(payload or {})
        if delta is None:
            continue
        notices = (await session.scalars(active.where(Notification.business_id == root))).all()
        if delta <= 0:
            for notice in notices:
                notice.type = EVENT + "_resolved"
                notice.title = f"已解除 · 订单 {root} 实付超额"
                notice.content = f"当前应付 ¥{paid_value(payload['amount']):,.2f}，实付 ¥{paid_value(payload['paid_amount']):,.2f}"
                notice.read_at = notice.read_at or datetime.now(UTC)
                notice.level = "normal"
            continue
        body = (f"订单 {root} · 应付 ¥{paid_value(payload['amount']):,.2f}，"
                f"实付 ¥{paid_value(payload['paid_amount']):,.2f}，超出 ¥{delta:,.2f}。请核对订单和支付记录。")
        for notice in notices:
            notice.content = body
        for uid in set(admins) - {n.user_id for n in notices}:
            await notify(session, user_id=uid, type_=EVENT, business_type="jst_order", business_id=root,
                         title=f"实付超过应付 · 订单 {root}", content=body, level_override="urgent",
                         channel_settings_override={"inapp_enabled": settings.get("inapp_enabled", True)})
    await session.flush()
