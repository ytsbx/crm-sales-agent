"""Reconcile Shengsuan adjustments without changing order or payment balances."""
from collections import defaultdict
from decimal import Decimal, InvalidOperation

from sqlalchemy import select

from .jst_order_store import JstOrder


def eligible(data):
    return (data.get("status") == "Sent" and not data.get("unsupported_currency")
            and data.get("currency") in (None, "", "CNY", "RMB")
            and not data.get("original_order_id") and not data.get("service_parent_id")
            and not data.get("replacement_only") and not data.get("merged_split"))


def pending_refs(rows):
    """Use the same complete member set as apply_sales, including after a split changes."""
    groups = defaultdict(dict)
    for oid, data in rows:
        ref = data["sales_review"]["ref"]
        if ref:
            groups[ref][oid] = data
    pending = []
    for ref, members in groups.items():
        ids = sorted(members)
        if all(eligible(v) for v in members.values()) and any(
            (v.get("verified_sales") or {}).get("members") != ids for v in members.values()
        ):
            pending.append(ref)
    return sorted(pending)


def money(value):
    result = Decimal(str(value))
    if not result.is_finite() or abs(result) >= 10**14 or result != result.quantize(Decimal(".01")):
        raise ValueError("invalid sales figure")
    return result


def reconcile(records, report):
    """Require a unique matching original, quantity and independently balanced adjustment."""
    groups = defaultdict(list)
    for row in report:
        groups[row[0]].append(row)
    verified = {}
    for ref, members in records.items():
        if not ref or len(groups[ref]) != 1 or not members:
            continue
        _, representative, qty, before, net, adjustment, refunds = groups[ref][0]
        if str(representative) not in {str(k) for k in members}:
            continue
        if any(not eligible(v) for v in members.values()):
            continue
        if len({v.get("shop_id") for v in members.values()}) != 1:
            continue
        try:
            qty, before, net, adjustment, refunds = map(money, (qty, before, net, adjustment, refunds))
            # Refunds are already deducted by the board. Do not subtract them twice.
            if qty <= 0 or net < 0 or before + adjustment != net or refunds != 0:
                continue
            units = [money(i["quantity"]) for v in members.values() for i in v["items"]]
            if any(n < 0 for n in units) or sum(units) != qty:
                continue
            if len(members) == 1:
                values = {next(iter(members)): net}
            else:
                # Never allocate a shared amount by averaging it across children.
                if not all(v.get("is_split") for v in members.values()):
                    continue
                values = {oid: money(v["amount"]) for oid, v in members.items()}
                if min(values.values()) < 0 or sum(values.values()) != net:
                    continue
            for oid, amount in values.items():
                verified[oid] = {"amount": str(amount), "members": sorted(members)}
        except (InvalidOperation, ValueError, KeyError, TypeError):
            continue
    return verified


async def by_ref(session, refs, *, lock=False):
    query = select(JstOrder).where(JstOrder.payload["sales_review"]["ref"].as_string().in_(refs))
    if lock:
        query = query.with_for_update()
    groups = defaultdict(dict)
    for obj in (await session.scalars(query)).all():
        groups[obj.payload["sales_review"]["ref"]][obj.order_id] = obj
    return groups


async def save_report(session, refs, report, versions):
    groups = await by_ref(session, refs, lock=True)
    count = 0
    for ref, objects in groups.items():
        records = {oid: obj.payload for oid, obj in objects.items()}
        if any(v["sales_review"]["version"] != versions.get(k) for k, v in records.items()):
            continue
        validated = reconcile({ref: records}, report)
        for oid, obj in objects.items():
            obj.payload = dict(obj.payload, verified_sales=validated.get(oid))
        count += len(validated)
    return count


async def apply_sales(session, snapshots, amounts):
    adjusted = {oid: v for oid, v in snapshots.items() if v.get("sales_review")}
    if not adjusted:
        return
    groups = await by_ref(session, {v["sales_review"]["ref"] for v in adjusted.values()})
    linked_roots = {int(v["original_order_id"]) for v in adjusted.values() if v.get("original_order_id")}
    for oid, data in adjusted.items():
        root = int(data.get("original_order_id") or oid)
        amounts[root] = None
        if root in linked_roots:
            continue
        members = groups[data["sales_review"]["ref"]]
        if members and all(eligible(obj.payload) and
                           (obj.payload.get("verified_sales") or {}).get("members") == sorted(members)
                           for obj in members.values()) and oid in members and root == oid:
            amounts[oid] = money(members[oid].payload["verified_sales"]["amount"])
