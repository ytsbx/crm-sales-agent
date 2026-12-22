"""只接受聚水潭同一张出库、同一行的单位成本。"""
from decimal import Decimal, InvalidOperation


def number(value):
    try:
        n = Decimal(str(value))
    except InvalidOperation:
        return None
    return n if n.is_finite() and 0 <= n < 10**14 else None


DAILY_FEE_PREFIX = "【日发快递费】"


FEE_PREFIXES = (DAILY_FEE_PREFIX, "（日发快递费）")


def fee_name(column):
    from sqlalchemy import func, or_
    return or_(*(func.coalesce(column, "").startswith(prefix) for prefix in FEE_PREFIXES))


def fee_skus():
    from sqlalchemy import select
    from app.modules.product.model import Sku
    return select(Sku.sku_code).where(Sku.deleted_at.is_(None), fee_name(Sku.name))


async def fee_codes(session):
    return set((await session.execute(fee_skus())).scalars())


def daily_fee_item(item, codes=()):
    return (str(item.get("name") or "").startswith(FEE_PREFIXES)
            or str(item.get("sku_id") or "").strip() in codes)


def daily_fee_only(raw, codes=()):
    lines = (raw or {}).get("items")
    return bool(lines) and all(daily_fee_item(i, codes) for i in lines)


def zero_cost_sale(item, codes=()):
    if daily_fee_item(item, codes):
        return False
    amount = number(item.get("sale_amount"))
    if amount is None:
        amount = (number(item.get("sale_price")) or 0) * (number(item.get("qty")) or 0)
    # Repeated zeroes from the outbound API are not independent cost evidence.
    return amount > 0 and number(item.get("cost_price")) == 0


def fill_missing(row, source, *, recheck_zero=False):
    if (not source or row.get("status") != "Confirmed" or source.get("status") != "Confirmed"
            or any(not row.get(k) or str(row[k]) != str(source.get(k)) for k in ("io_id", "o_id"))
            # 供销店铺编号可以是数字 0，双方仍须明确且一致
            or row.get("shop_id") is None or not str(row["shop_id"]).strip()
            or source.get("shop_id") is None or str(row["shop_id"]) != str(source["shop_id"])
            or str(row.get("currency") or "").strip().upper() not in ("", "CNY", "RMB")
            or str(source.get("currency") or "").strip().upper() not in ("", "CNY", "RMB")):
        return row
    lines = source.get("items") or []
    by_id = {str(i.get("ioi_id")): i for i in lines}
    items = row.get("items") or []
    if len(lines) != len(by_id) or len({str(i.get("ioi_id")) for i in items}) != len(items):
        return row
    result = []
    for item in items:
        prev = by_id.get(str(item.get("ioi_id")))
        if (prev and item.get("ioi_id") and item.get("sku_id") and prev.get("sku_id") == item["sku_id"]
                and number(item.get("qty")) and number(prev.get("qty")) == number(item["qty"])
                and number(prev.get("cost_price")) is not None
                and (item.get("cost_price") is None or
                     (recheck_zero and zero_cost_sale(item)
                      and number(prev["cost_price"]) > 0))):
            item = {**item, "cost_price": prev["cost_price"]}
        if "_verified_zero_cost" in item:
            item = {k: v for k, v in item.items() if k != "_verified_zero_cost"}
        result.append(item)
    return {**row, "items": result}


def closed_day(ship):
    from app.core.timebase import today_business, to_business
    return bool(ship.io_date and to_business(ship.io_date).date() < today_business())


async def retry_missing(rows, reader, attempted, codes=(), *, before=None):
    missing = {int(r["io_id"]) for r in rows if r.get("status") == "Confirmed"
               and (before is None or "0001-01-01" <= str(r.get("io_date") or "")[:10] < before.isoformat())
               and any(not daily_fee_item(i, codes) and i.get("cost_price") is None for i in r.get("items") or [])} - attempted
    if not missing:
        return rows
    source = {}
    keys = sorted(missing)
    for offset in range(0, len(keys), 50):
        batch = keys[offset:offset+50]
        data = await reader({"io_ids": batch, "page_index": 1})
        if data.get("page") != 1 or data.get("has_next") is not False:
            raise ValueError("出库成本补查分页不完整")
        for r in data["records"]:
            key = int(r["io_id"])
            if key not in batch or key in source:
                raise ValueError("出库成本补查返回重复或无关单据")
            source[key] = r
        attempted.update(batch)
    return [fill_missing(row, source.get(int(row["io_id"])), recheck_zero=True) for row in rows]


def verified_web_costs(rows, expected_due):
    """核对聚水潭国内利润（应付）。仅返回商品成本，网页运费是模板估算。"""
    import re

    if not isinstance(rows, list) or not rows or len(rows) != len(expected_due):
        raise ValueError("网页订单数量不一致")
    amount = r"([0-9]{1,14}(?:\.[0-9]{1,6})?)"
    pattern = re.compile(r"(-?[0-9]{1,14}(?:\.[0-9]{1,6})?)\(" + "-".join([amount]*3) + r"\)")
    verified = {}
    seen = set()
    for key, formula in rows:
        if not isinstance(key, str) or not re.fullmatch("[1-9][0-9]{0,17}", key):
            raise ValueError("网页订单号无效")
        oid = int(key)
        if oid not in expected_due or oid in seen:
            raise ValueError("网页订单重复或超出范围")
        seen.add(oid)
        match = pattern.fullmatch(formula.strip()) if isinstance(formula, str) else None
        if match:
            profit, due, cost, estimated = map(Decimal, match.groups())
            if due == number(expected_due[oid]) and due - cost - estimated == profit:
                verified[oid] = cost
    return verified


async def single_batch_dues(session, keys, *, splits=None):
    """一张有效出库，拆单须有独立凭证，排除合单，所有已知应付必须一致。实付不用于代推。"""
    from collections import Counter
    from sqlalchemy import select
    from app.modules.order.jst_order_store import JstOrder, original_order_id
    from app.modules.order.jst_paid import exported_supply_totals
    from app.modules.shipment.model import JstShipment

    if not keys:
        return {}
    batches = (await session.scalars(select(JstShipment).where(
        JstShipment.o_id.in_(keys), JstShipment.status == "Confirmed"))).all()
    counts = Counter(b.o_id for b in batches)
    snapshots = dict((await session.execute(select(JstOrder.order_id, JstOrder.payload)
        .where(JstOrder.order_id.in_(keys)))).all())
    parents = set((await session.scalars(select(original_order_id())
        .where(original_order_id().in_(keys)))).all())
    exported = await exported_supply_totals(session, keys)
    from app.modules.shipment.service import _verified_split_dues
    eligible = {b.o_id: b.id for b in batches if counts[b.o_id] == 1
                and b.o_id not in parents and "供销" in (b.order_type or "")
                and (snapshots.get(b.o_id) or {}).get("is_split")}
    verified = await _verified_split_dues(session, [b for b in batches if b.o_id in eligible],
                                          snapshots, eligible, set(eligible))
    if splits is not None:
        splits.update(verified)
    expected = {}
    for b in batches:
        data = snapshots.get(b.o_id) or {}
        if (counts[b.o_id] != 1 or b.o_id in parents or data.get("is_merge")
                or (data.get("is_split") and b.o_id not in verified)
                or data.get("merged_split") or data.get("original_order_id") or data.get("unsupported_currency")
                or data.get("currency") not in (None, "", "CNY", "RMB")
                or str((b.raw or {}).get("currency") or "").upper() not in ("", "CNY", "RMB")
                or data.get("status") in ("Merged", "Split", "Cancelled", "Delete", "SentCancelled")):
            continue
        amounts = {number(v) for v in (data.get("amount"), exported.get(b.o_id, (None, None))[1],
                                       b.pay_amount) if v is not None}
        if len(amounts) == 1 and None not in amounts:
            expected[b.o_id] = (b.io_id, amounts.pop())
    return expected


QUALITY_TAG = r"(^|[,，]) *质量问题[!！❗ ]*([,，]|$)"
SERVICE_NUMBER = r"^S[0-9]+$"
PART_SKU = "BFPJ"


def quality_parts_only(raw):
    import re
    items = raw.get("items") or []
    return bool(items and re.fullmatch(SERVICE_NUMBER, str(raw.get("so_id") or "").strip())
                and re.search(QUALITY_TAG, str(raw.get("labels") or ""))
                and all(i.get("sku_id") == PART_SKU for i in items))


def missing_parts_only(raw):
    """按补发类型、完整漏发标签和全部实发 SKU 识别，不据此推断金额。"""
    import re
    raw = raw or {}
    items = raw.get("items") or []
    types = str(raw.get("order_type") or "").replace("，", ",").split(",")
    tags = str(raw.get("labels") or "").replace("，", ",").split(",")
    return bool(items and "补发订单" in {t.strip() for t in types}
                and any(re.fullmatch(r"(?:[\u4e00-\u9fffA-Za-z0-9]+仓)?漏发", tag.strip()) for tag in tags)
                and all(item.get("sku_id") == PART_SKU for item in items))


def needs_cost(row, codes=()):
    return bool(row.get("items")) and any(not daily_fee_item(i, codes) and (i.get("cost_price") is None or zero_cost_sale(i)) for i in row["items"])


def consistent_web_cost(items, cost):
    # A zero total needs a matched web formula and no positive line cost.
    return cost is not None and (cost > 0 or not any(number(i.get("cost_price")) for i in items))


async def web_totals(session, ships):
    pending = [s for s in ships if s.o_id and (s.raw or {}).get("_web_cost") and needs_cost(s.raw)]
    result = {}
    for start in range(0, len(pending), 1000):
        chunk = pending[start:start+1000]
        splits = set()
        dues = await single_batch_dues(session, {s.o_id for s in chunk}, splits=splits)
        for ship in chunk:
            proof = ship.raw["_web_cost"]
            if ship.o_id in splits and not proof.get("sku_checked"):
                continue
            if dues.get(ship.o_id) == (ship.io_id, number(proof.get("due"))):
                cost = number(proof.get("cost"))
                if consistent_web_cost(ship.raw["items"], cost):
                    result[ship.id] = cost
    return result


def pending_parts_zero(raw, cost):
    return (cost == 0 and missing_parts_only(raw)
            and any(number(i.get("cost_price")) is None for i in raw["items"]))


async def free_missing_parts(session, ships):
    """漏发补寄只免新增商品成本，原始行、运费及回款不动。"""
    from app.modules.order.jst_paid import exported_supply_totals

    def eligible(ship):
        raw = ship.raw or {}
        if getattr(ship, "status", None) != "Confirmed" or not missing_parts_only(raw):
            return False
        proof = raw.get("_web_cost")
        if proof is not None and (not isinstance(proof, dict) or number(proof.get("cost")) != 0
                                  or number(proof.get("due")) != 0):
            return False
        return (ship.order_type == raw.get("order_type")
                and set(ship.order_type.split(",")) == {"补发订单", "供销Plus"}
                and "质量问题" not in str(raw.get("labels"))
                and all(v is None or number(v) == 0 for v in
                        (ship.pay_amount, ship.buyer_paid_amount, raw.get("pay_amount"), raw.get("buyer_paid_amount")))
                and all(number(i.get("qty")) and (i.get("cost_price") is None or number(i["cost_price"]) == 0)
                        and (i.get("sale_amount") is None or number(i["sale_amount"]) == 0)
                        for i in raw["items"]))

    candidates = [s for s in ships if s.o_id and eligible(s)]
    result = set()
    for pos in range(0, len(candidates), 500):
        chunk = candidates[pos:pos+500]
        keys = {s.o_id for s in chunk}
        payments = await exported_supply_totals(session, keys)
        splits = set()
        dues = await single_batch_dues(session, keys, splits=splits)
        result.update(s.id for s in chunk if s.o_id not in splits and payments.get(s.o_id) == (0, 0)
                      and dues.get(s.o_id) == (s.io_id, 0))
    return result


async def actual_web_totals(session, ships):
    """仅凭完整免费漏发证据认定无新增成本，其他缺行零值继续待核。"""
    ships = list(ships)
    totals = await web_totals(session, ships)
    for ship in ships:
        if pending_parts_zero(ship.raw, totals.get(ship.id)):
            del totals[ship.id]
    for key in await free_missing_parts(session, ships):
        totals.setdefault(key, Decimal(0))
    return totals


async def reconcile_costs(session, rows, *, verified=None, sku_checked=False, export_only=None):
    """按出库单更新成本快照，不触碰客户归属、订单金额或商品主档。"""
    from sqlalchemy import select
    from app.modules.shipment.model import JstShipment
    from app.modules.shipment.service import _digest

    source = {int(r["io_id"]): r for r in rows}
    if len(source) != len(rows):
        raise ValueError("重复出库单")
    batches = (await session.scalars(select(JstShipment).where(
        JstShipment.io_id.in_(source), JstShipment.status == "Confirmed")
        .order_by(JstShipment.io_id).with_for_update())).all()
    candidates = {}
    for b in batches:
        ref = source[b.io_id]
        if (not b.o_id or not b.raw or str(b.o_id) != str(ref.get("o_id"))
                or b.shop_id != str(ref.get("shop_id")) or ref.get("status") != "Confirmed"
                or str(ref.get("currency") or "").upper() not in ("", "CNY", "RMB")):
            continue
        def signature(items):
            return sorted((str(i.get("ioi_id")), str(i.get("sku_id")), str(i.get("qty")))
                          for i in items)
        if signature(b.raw.get("items") or []) != signature(ref.get("items") or []):
            continue
        raw = fill_missing(b.raw, ref, recheck_zero=True)
        if raw != b.raw:
            raw.pop("_web_cost", None)
            b.raw, b.raw_digest = raw, _digest(raw)
        if needs_cost(raw) and needs_cost(ref):
            candidates[b.o_id] = b
    splits = set()
    dues = await single_batch_dues(session, set(candidates), splits=splits)
    if export_only is not None:
        export_only.update(splits)
    result = {}
    for oid, b in candidates.items():
        if oid not in dues or dues[oid][0] != b.io_id:
            continue
        due = dues[oid][1]
        if verified is not None:
            if oid in splits and not sku_checked:
                continue
            proof = verified.get(oid)
            if not proof or proof[:3] != (b.io_id, b.raw_digest, due):
                continue
            if not consistent_web_cost(b.raw["items"], number(proof[3])):
                continue
            raw = {**b.raw, "_web_cost": {"cost": str(proof[3]), "due": str(due)}}
            if sku_checked:
                raw["_web_cost"]["sku_checked"] = True
            b.raw, b.raw_digest = raw, _digest(raw)
        elif ((oid in splits and not (b.raw.get("_web_cost") or {}).get("sku_checked"))
              or number((b.raw.get("_web_cost") or {}).get("due")) != due
              or not consistent_web_cost(b.raw["items"], number((b.raw.get("_web_cost") or {}).get("cost")))):
            result[oid] = (b.io_id, b.raw_digest, due)
    return result
