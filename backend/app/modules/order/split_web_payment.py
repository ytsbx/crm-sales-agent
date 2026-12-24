"""Read-only distribution payment logs for sales attribution, never bank receipts."""
from collections import Counter, defaultdict
from datetime import datetime
import hashlib
import json
import re

from .jst_paid import paid_value


def group_key(shop, ref):
    return hashlib.sha256(json.dumps([str(shop), ref]).encode()).hexdigest()


def evidence(lines, hints, logs):
    """Require both a complete order query and an unfiltered reverse receipt lookup."""
    counts = Counter()
    hits = defaultdict(list)
    for log in logs:
        key = str(log["oid"])
        if not key.isdecimal() or int(key) not in lines:
            raise ValueError("付款日志超出查询范围")
        hits[int(key)].append(log)
        counts[str(log["receipt"]).lower()] += 1
    result = {}
    for oid, items in lines.items():
        if len(hits[oid]) != 1 or not items or oid not in hints:
            continue
        log = hits[oid][0]
        token = str(log["receipt"]).lower()
        if (not re.fullmatch("[0-9a-f]{32}", token) or counts[token] != 1
                or log.get("owners") != [str(oid)]):
            continue
        head = items[0]
        fields = ("内部订单号", "下单时间", "店铺编号", "线上订单号", "订单类型", "应付金额", "已付金额", "运费")
        if any(any(i.get(k) != head.get(k) for k in fields)
               or str(i.get("币种") or "").strip().upper() not in ("", "人民币", "CNY", "RMB")
               or not i.get("商品编码") or not paid_value(i.get("数量")) for i in items):
            continue
        shop = str(head.get("店铺编号") or "")
        ref = str(head.get("线上订单号") or "")
        if (str(head.get("内部订单号")) != str(oid) or head.get("订单类型") not in ("普通订单,供销+", "普通订单,供销Plus")
                or not shop.isdecimal() or not int(shop) or not ref
                or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", hints[oid])):
            continue
        due, paid, freight = [paid_value(head.get(k)) for k in ("应付金额", "已付金额", "运费")]
        amounts = [paid_value(i.get("商品金额")) for i in items]
        if (not due or due != paid or paid != paid_value(log["amount"]) or freight is None
                or None in amounts or sum(amounts) + freight != due):
            continue
        created = datetime.fromisoformat(str(head["下单时间"]))
        if datetime.fromisoformat(log["time"]) < created:
            continue
        result[oid] = dict(due=due, online=ref, shop=shop,
                           receipt=hashlib.sha256(token.encode()).hexdigest(),
                           group=group_key(shop, hints[oid]))
    return result


async def save_verified(session, row, value, *, anchor=None):
    from .pending_sales import eligible, save, split_unique
    tracking = str((row.raw or {}).get("l_id") or "")
    if (row.status != "Confirmed" or not eligible(row, reuse=True) or not tracking
            or not row.raw_digest or not row.io_date or not row.io_id
            or row.order_type != "普通订单,供销Plus" or row.shop_id != value["shop"]
            or (row.so_id and row.so_id != value["online"]) or row.pay_amount not in (None, value["due"])):
        return False
    # The outbound API may omit so_id. Require a stable, unique shipment from
    # before the browser query and a confirmed aftersale on this exact order.
    if not row.so_id:
        from sqlalchemy import select
        from app.modules.integration.model import ExternalRecord as E
        if anchor != (row.io_id, row.raw_digest) or not await session.scalar(select(E.id).where(
                E.system_type == "jushuitan", E.object_type == "order_after_sale",
                E.order_key == str(row.o_id), E.payload["status"].as_string() == "Confirmed").limit(1)):
            return False
    proof = dict(tracking=tracking, digest=row.raw_digest,
                 **{k: value[k] for k in ("receipt", "group", "online")})
    if not await split_unique(session, row, proof):
        return False
    return await save(session, row, value["due"], "split_web", proof=proof)


async def verified_dues(session, ships):
    """Reuse the sales proof without creating a missing ERP order or financial payment."""
    from sqlalchemy import select
    from app.modules.integration.model import ExternalRecord as E
    from .pending_sales import KIND, SYSTEM, apply_pending
    by_key = {str(s.o_id): s for s in ships if s.status == "Confirmed"
              and s.order_type == "普通订单,供销Plus" and s.o_id}
    if not by_key:
        return {}
    records = await session.execute(select(E.external_id, E.payload).where(
        E.system_type == SYSTEM, E.object_type == KIND, E.currency == "CNY", E.shop_id == "*",
        E.external_id == E.dedupe_key, E.external_id.in_(by_key.keys()),
        E.payload["source"].as_string() == "split_web"))
    proofs = {by_key[k].o_id: p for k, p in records}
    selected = [s for s in by_key.values() if s.o_id in proofs]
    dues = {}
    await apply_pending(session, selected, {s.o_id:s.id for s in selected}, {}, dues)
    return {oid: (due, proofs[oid]["group"]) for oid, due in dues.items() if due}
