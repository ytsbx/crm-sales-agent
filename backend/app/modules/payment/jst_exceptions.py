"""Read-only payment exceptions backed by original order or refund evidence."""
from datetime import UTC, datetime
from decimal import Decimal
from sqlalchemy import select
from app.modules.order.jst_paid import ExternalRecord as E, SYSTEM, paid_value, record_digest, JstShipment as S

KIND = "receivable_exception"
FREE = "无需付款"
REFUND = "已全退"


def zero_evidence(row):
    if (row.get("status") != "Sent" or row.get("unsupported_currency")
            or row.get("currency") not in (None, "", "CNY", "RMB")
            or any(row.get(k) for k in ("original_order_id", "invalid_payment_fields", "payment_conflict",
                                        "merged_split", "is_merge"))
            or (row.get("has_merge_or_payment") and not (
                row.get("order_type") == "普通订单" and row.get("confirmed_zero_payment") is True))
            or paid_value(row.get("amount")) != 0
            or (row.get("paid_amount") is not None and paid_value(row["paid_amount"]) != 0)):
        return
    from app.modules.shipment.service import _zero_service_order
    code = row.get("online_order_no")
    if row.get("order_type") == "普通订单" and _zero_service_order(code, 0, 0) and paid_value(row.get("paid_amount")) == 0:
        return dict(source="聚水潭零元售后", code=code, status=FREE)
    if ("补发订单" in (row.get("order_type") or "") and row.get("is_split") is False
            and row.get("service_parent_id") and row.get("service_case_id")):
        return dict(source="聚水潭免费补发", status=FREE, code=code,
                    parent=row["service_parent_id"], case=row["service_case_id"])


def refund_evidence(grid, report):
    ref, oid, qty, sales, net, adjustment, refund = report
    amount = paid_value(grid.get("amount"))
    if (not amount or grid.get("ref") != ref or grid.get("id") != oid or grid.get("refunded") is not True
            or grid.get("sent") is not True or grid.get("monthly") is not True
            or paid_value(grid.get("paid")) != amount or paid_value(refund) != amount
            or any(paid_value(v) != 0 for v in (qty, sales, net, adjustment))):
        return
    return dict(status=REFUND, source="聚水潭订单页及聚胜算订单利润", ref=ref,
                amount=str(amount), refund=str(refund), report=report, grid=grid)


async def save(session, oid, shop, proof, kind=KIND):
    now = datetime.now(UTC)
    key = str(oid)
    fact = dict(system_type=SYSTEM, shop_id=str(shop), object_type=kind, order_key=key,
                external_id=key, dedupe_key=key, currency="CNY", payload=proof,
                first_seen_at=now, last_seen_at=now)
    exists = await session.scalar(select(E.id).where(E.system_type == SYSTEM, E.object_type == kind,
                                                     E.external_id == key))
    if exists is None:
        session.add(E(**fact, raw_digest=record_digest(fact)))
        return 1
    return 0


async def verified(session, ids, snapshots, exports):
    if not ids:
        return {}
    facts = (await session.scalars(select(E).where(E.system_type == SYSTEM, E.object_type == KIND,
        E.currency == "CNY", E.external_id == E.dedupe_key, E.external_id.in_(list(map(str, ids)))))).all()
    if not facts:
        return {}
    batches = {}
    for s in await session.scalars(select(S).where(S.status == "Confirmed",
            S.o_id.in_([int(f.external_id) for f in facts]))):
        batches.setdefault(s.o_id, []).append(s)
    result = {}
    for f in facts:
        k, p = int(f.external_id), f.payload or {}
        slips = batches.get(k, [])
        if not slips or any(str(s.shop_id) != f.shop_id or (s.raw or {}).get("currency") not in
                            (None, "", "CNY", "RMB") for s in slips):
            continue
        if p.get("status") == FREE:
            if (k in snapshots and zero_evidence({**snapshots[k], "online_order_no": slips[0].so_id}) != p
                    or any(v not in (None, 0) for v in exports.get(k, ()))
                    or any(s.pay_amount != 0 or s.buyer_paid_amount not in (None, 0)
                           or not p.get("code") or s.so_id != p["code"]
                           or ("补发订单" in (s.order_type or "")) != bool(p.get("case")) for s in slips)):
                continue
        elif p.get("status") == REFUND:
            if (k in snapshots or k in exports or len(slips) != 1 or "拼多多" not in (slips[0].shop_name or "")
                    or "月结（业务用）" not in (slips[0].labels or "") or slips[0].order_type != "普通订单"
                    or not isinstance(p.get("report"), list) or len(p["report"]) != 7
                    or p["report"][1] != str(k) or refund_evidence(p["grid"], p["report"]) != p
                    or slips[0].pay_amount not in (None, Decimal(p["amount"]))):
                continue
        else:
            continue
        result[k] = p
    return result


async def charged_replacements(session, slips, snapshots):
    """Only for receivables. The sales board still applies its own parent rules."""
    from app.modules.order.jst_order_store import JstOrder
    allowed, parents, children = set(), set(), set()
    for slip in slips:
        k = slip.o_id
        d = snapshots.get(k, {})
        if (set((slip.order_type or "").split(",")) != {"补发订单", "供销Plus"}
                or set((d.get("order_type") or "").split(",")) != {"补发订单", "供销Plus"}
                or d.get("merged_split") or d.get("payment_conflict") or d.get("original_order_id")
                or not d.get("split_receipt") or not d.get("split_tracking") or not d.get("source_group")
                or not slip.pay_amount or slip.pay_amount != paid_value(d.get("amount"))
                or slip.pay_amount != paid_value(d.get("paid_amount"))):
            continue
        parent = d.get("service_parent_id")
        if parent and d.get("service_case_id") and str(parent).isdigit():
            parents.add(str(parent))
            children.add(k)
        elif not parent and "收费补发" in (slip.labels or "").replace("，", ",").split(","):
            allowed.add(k)
    if not parents:
        return allowed
    facts = (await session.scalars(select(E).where(E.system_type == SYSTEM,
        E.object_type == "cancelled_replacement", E.currency == "CNY", E.external_id.in_(parents)))).all()
    for fact in facts:
        parent, data = int(fact.external_id), fact.payload
        if not data.get("group") or data.get("status") != "Cancelled":
            continue
        if await session.scalar(select(S.id).where(S.o_id == parent, S.status == "Confirmed").limit(1)):
            continue
        items = dict((await session.execute(select(JstOrder.order_id, JstOrder.payload).where(
            JstOrder.q_source_group == data["group"]))).all())
        current = items.pop(parent, None)
        if current and current.get("status") != "Cancelled":
            continue
        if (not items or len({v.get("service_case_id") for v in items.values()}) != 1
                or not all(v.get("service_case_id") and str(v.get("service_parent_id")) == str(parent)
                    and str(v.get("shop_id")) == fact.shop_id and v.get("is_split") and v.get("status") == "Sent"
                    and not v.get("original_order_id") and v.get("split_receipt") and v.get("split_tracking")
                    and paid_value(v.get("amount")) and paid_value(v.get("amount")) == paid_value(v.get("paid_amount"))
                    and not v.get("unsupported_currency") for v in items.values())):
            continue
        if sum(paid_value(v["amount"]) for v in items.values()) == paid_value(data.get("amount")):
            allowed.update(items.keys() & children)
    return allowed


async def adjusted_monthly(session, unresolved, snapshots):
    """Release only a complete, reconciled set with explicit order-level monthly tags."""
    from app.modules.order.jst_sales_review import by_ref, eligible
    refs = {(snapshots[k].get("sales_review") or {}).get("ref") for k in unresolved
            if snapshots.get(k, {}).get("monthly_billing") is True}
    refs.discard(None)
    if not refs:
        return set()
    verified_ids = set()
    for ref, members in (await by_ref(session, refs)).items():
        if not ref or len(members) < 2:
            continue
        group = [obj.payload for obj in members.values()]
        if len({v.get("shop_id") for v in group}) != 1 or not group[0].get("shop_id"):
            continue
        for v in group:
            proof = v.get("verified_sales") or {}
            if (not eligible(v) or not v.get("is_split") or v.get("is_merge") or v.get("payment_conflict")
                    or v.get("monthly_billing") is not True or proof.get("members") != sorted(members)
                    or not paid_value(v.get("amount")) or paid_value(proof.get("amount")) != paid_value(v["amount"])):
                break
        else:
            verified_ids.update(k for k in members if k in unresolved and snapshots[k] == members[k].payload)
    return verified_ids
