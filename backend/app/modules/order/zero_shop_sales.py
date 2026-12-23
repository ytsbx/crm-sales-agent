"""仅供榜单使用。无店铺拆单须逐笔匹配聚胜算、订单和独立出库。"""
from collections import defaultdict
from zoneinfo import ZoneInfo

from sqlalchemy import and_, or_, select

from app.modules.integration.model import ExternalRecord as Review
from app.modules.order.jst_order_store import JstOrder as Order
from app.modules.order.jst_paid import paid_value
from app.modules.shipment.model import JstShipment as Shipment

_KIND = "普通订单,供销Plus"
_REVIEW = (Review.system_type == "jushuitan", Review.object_type == "shipment_profit_review")


def eligible_zero_shop_split(p):
    return (p.get("shop_id") == "0" and p.get("is_split") is True
            and p.get("status") == "Sent" and p.get("channel") == "供销分销"
            and p.get("order_type") == _KIND and p.get("currency") in (None, "", "CNY", "RMB")
            and not any(p.get(k) for k in ("original_order_id", "service_parent_id", "is_merge",
                "merged_split", "sales_review", "source_group", "split_receipt", "replacement_only")))


def _single(items):
    return items[0] if isinstance(items, list) and len(items) == 1 and isinstance(items[0], dict) else {}


def _match(review, order, shipment):
    p, s, r = order.payload, shipment, review.payload
    raw = s.raw or {}
    item, line = _single(p.get("items")), _single(raw.get("items"))
    due = paid_value(p.get("amount"))
    checks = r.get("checks")
    if not (
        eligible_zero_shop_split(p) and s.status == "Confirmed" and s.order_type == _KIND
        and review.shop_id == s.shop_id == "0" and review.currency == "CNY"
        and raw.get("currency") in (None, "", "CNY", "RMB")
        and str(s.o_id) == review.external_id == review.dedupe_key == str(r.get("oid"))
        and str(s.io_id) == str(r.get("outbound")) and r.get("type") == _KIND
        and s.io_date and s.io_date.astimezone(ZoneInfo("Asia/Shanghai")).date().isoformat() == r.get("shipmentDay")
        and r.get("source") == "聚胜算订单利润" and r.get("reversal") is False
        and isinstance(checks, dict) and {"costDelta", "grossDelta", "refundDelta", "operatingDelta"} <= checks.keys()
        and all(paid_value(v) == 0 for v in checks.values())
        and all(paid_value(r.get(k)) == 0 for k in (
            "refund", "adjustment", "returnedQty", "preRefund", "postRefund", "freightIncome"))
        and s.freight == 0 and s.drp_co_id_from and str(s.drp_co_id_from) == str(p.get("distributor_id"))
        and s.so_id and s.so_id == order.online_order_no and raw.get("l_id") and line.get("oi_id")
        and item.get("sku") and item["sku"] == line.get("sku_id") and not item.get("gift")
        and paid_value(item.get("quantity")) == paid_value(line.get("qty")) == paid_value(r.get("shippedQty")) == 1
        and due and due == round(due, 2) == s.pay_amount == paid_value(p.get("paid_amount"))
        == paid_value(item.get("amount")) == paid_value(line.get("sale_amount")) == paid_value(r.get("netSales"))
    ):
        return None
    return due


async def _verify_group(session, group):
    ids = {r.external_id for r in group}
    if not 2 <= len(group) <= 100 or len(ids) != len(group) or not all(
        i and i.isascii() and i.isdigit() and len(i) <= 18 for i in ids
    ):
        return {}
    oids = {int(i) for i in ids}
    if await session.scalar(select(Order.order_id).where(Order.q_original_order_id.in_(oids)).limit(1)):
        return {}
    pairs = (await session.execute(select(Order, Shipment).join(
        Shipment, Shipment.o_id == Order.order_id).where(Order.order_id.in_(oids)))).all()
    if len(pairs) != len(group):
        return {}
    by_id = {r.external_id: r for r in group}
    dues, tracking, online, lines = {}, set(), set(), set()
    for order, s in pairs:
        review = by_id.get(str(s.o_id))
        if not review or not (due := _match(review, order, s)):
            return {}
        dues[s.o_id] = due
        tracking.add(str(s.raw["l_id"]).strip())
        online.add(s.so_id)
        lines.add(str(s.raw["items"][0]["oi_id"]))
    if (any(len(keys) != len(group) or keys.intersection({"", "0"}) for keys in (set(dues), tracking, online, lines))
            or len({s.drp_co_id_from for _, s in pairs}) != 1):
        return {}
    conflict = await session.scalar(select(Shipment.id).where(
        Shipment.id.notin_([s.id for _, s in pairs]),
        or_(Shipment.q_l_id.in_(tracking), and_(Shipment.shop_id == "0", Shipment.so_id.in_(online)))
    ).limit(1))
    return {} if conflict else dues


async def verified_zero_shop_dues(session, candidates):
    if not candidates:
        return {}
    # 先按索引找候选，再跨日期、人员和分页查整组，最终只返回当前请求的订单。
    refs = select(Review.payload["ref"].as_string()).where(
        *_REVIEW, Review.shop_id == "0", Review.dedupe_key.in_([str(i) for i in candidates]))
    groups = defaultdict(list)
    for review in (await session.execute(select(Review).where(
            *_REVIEW, Review.payload["ref"].as_string().in_(refs)))).scalars():
        ref = review.payload.get("ref")
        if isinstance(ref, str) and ref.strip():
            groups[ref].append(review)
    result = {}
    for group in groups.values():
        for oid, due in (await _verify_group(session, group)).items():
            if oid in candidates:
                result[oid] = due
    return result
