"""Bounded exception verification. Never insert a payment or alter an order."""
import asyncio
import json
from pathlib import Path
import subprocess
from sqlalchemy import select, or_, and_


def web(script, keys):
    result = subprocess.run(["/usr/sbin/runuser", "-u", "crm-jst-browser", "--", "env",
        "HOME=/var/lib/crm-jst-browser", "/usr/bin/node", str(Path(__file__).with_name(script)),
        *map(str, keys)], check=True, capture_output=True, text=True, timeout=100)
    return json.loads(result.stdout)


async def zero_orders(found, rows, check):
    from app.modules.payment.jst_exceptions import zero_evidence
    from app.modules.order.jst_paid import paid_value
    from jst_paid_preflight import read_page
    proofs = {}
    groups = {}
    for oid, item in found.items():
        proof = zero_evidence(item)
        if not proof or item.get("shop_id") != rows[oid][0]:
            continue
        if item.get("is_split"):
            groups.setdefault(item["online_order_no"], {})[oid] = proof
        else:
            proofs[oid] = proof
    # A sibling with an allocated receipt prevents clearing the zero child.
    if groups:
        check()
        page = await read_page(dict(so_ids=list(groups), page_index=1, page_size=100))
        if page.get("has_next") is not False:
            return proofs
        for code, group in groups.items():
            family = [r for r in page["items"] if r.get("online_order_no") == code]
            if (sum(r.get("status") == "Split" for r in family) != 1
                    or len({r["order_id"] for r in family}) != len(family)
                    or any(r.get("shop_id") != rows[next(iter(group))][0]
                           or r.get("status") not in ("Split", "Sent", "WaitConfirm")
                           or (r.get("status") != "Split" and not r.get("is_split"))
                           or r.get("unsupported_currency") or r.get("currency") not in (None, "", "CNY", "RMB")
                           or r.get("is_merge") or r.get("merged_split") or r.get("payment_conflict")
                           or (r.get("has_merge_or_payment") and not r.get("confirmed_zero_payment"))
                           or paid_value(r.get("amount")) != 0 or paid_value(r.get("paid_amount")) != 0
                           for r in family)):
                continue
            for r in family:
                oid = int(r["order_id"])
                if oid in group and zero_evidence(r) == group[oid] and r.get("shop_id") == rows[oid][0]:
                    proofs[oid] = group[oid]
    return proofs


async def refresh(factory, check, *, queue=None, only=None):
    from app.modules.payment.jst_exceptions import E, SYSTEM, KIND, S, refund_evidence, save
    from app.modules.order.jst_paid import JstOrder, MONTHLY_WEB_KIND
    from jst_paid_preflight import lookup
    zero = and_(S.pay_amount == 0, or_(S.order_type.contains("补发订单"), S.so_id.like("S%")))
    monthly = and_(S.shop_name.contains("拼多多"), S.labels.contains("月结（业务用）"),
                   S.order_type == "普通订单", S.pay_amount.is_(None), JstOrder.order_id.is_(None))
    stmt = select(S.o_id, S.shop_id, S.pay_amount).outerjoin(JstOrder, JstOrder.order_id == S.o_id).where(
        S.status == "Confirmed", S.io_date.is_not(None), S.o_id.is_not(None), or_(zero, monthly),
        or_(S.q_currency.is_(None), S.q_currency.in_(["", "CNY", "RMB"])))
    parents = select(JstOrder.q_service_parent_id).join(S, S.o_id == JstOrder.order_id).where(
        S.status == "Confirmed", S.order_type.contains("补发订单"), S.order_type.contains("供销"),
        JstOrder.q_service_parent_id.is_not(None), JstOrder.q_split_receipt.is_not(None))
    if only is not None:
        parents = parents.where(S.o_id.in_(only))
        stmt = stmt.where(S.o_id.in_(only))
    async with factory() as session:
        known = set(await session.scalars(select(E.external_id).where(
            E.system_type == SYSTEM, E.object_type.in_([KIND, MONTHLY_WEB_KIND]))))
        done = set(await session.scalars(select(E.external_id).where(
            E.system_type == SYSTEM, E.object_type == "cancelled_replacement")))
        needed = {int(k) for k in await session.scalars(parents.distinct()) if k.isdigit() and k not in done}
        candidates = {}
        for oid, shop, amount in await session.execute(stmt.distinct()):
            if str(oid) not in known:
                candidates.setdefault(oid, set()).add((str(shop), amount))
        if candidates:
            from app.modules.payment.jst_exceptions import paid_sample_splits
            roots = set(await session.scalars(select(JstOrder.q_original_order_id).where(
                JstOrder.order_id.in_(list(candidates)), JstOrder.q_original_order_id.is_not(None))))
            for children in (await paid_sample_splits(session, roots)).values():
                for child in children:
                    candidates.pop(child, None)
    rows = {k: next(iter(v)) for k,v in candidates.items() if len(v)==1}
    wanted = rows.keys() | needed
    keys = queue.schedule("exceptions", wanted) if queue else list(wanted)
    check_parents = [k for k in keys if k in needed][:30]
    if check_parents:
        found = await lookup({"o_ids":check_parents}, set(check_parents), check)
        async with factory.begin() as session:
            for oid, item in found.items():
                if (item.get("status") == "Cancelled" and item.get("source_group")
                        and "补发订单" in (item.get("order_type") or "") and item.get("shop_id")
                        and item.get("amount") and item.get("amount") == item.get("paid_amount")):
                    proof = dict(status="Cancelled", group=item["source_group"], amount=item["amount"])
                    await save(session,oid,item["shop_id"],proof,"cancelled_replacement")
        if queue:
            queue.checked("exceptions", check_parents)
    keys = [k for k in keys if k in rows]
    free = [k for k in keys if rows[k][1] == 0][:50]
    refunds = [k for k in keys if rows[k][1] is None][:6]
    proofs = {}
    if free:
        found = await lookup({"o_ids":free}, set(free), check)
        proofs.update(await zero_orders(found, rows, check))
        async with factory.begin() as session:
            for oid,p in proofs.items():
                await save(session, oid, rows[oid][0], p)
        if queue:
            queue.checked("exceptions", free)
    if refunds:
        check(browser=True)
        grid = await asyncio.to_thread(web, "refund_scope.cjs", refunds)
        if grid:
            check(browser=True)
            report = await asyncio.to_thread(web, "sales_report.cjs", [g["ref"] for g in grid])
            async with factory.begin() as session:
                for g in grid:
                    oid = int(g["id"])
                    matches = [r for r in report if r[0] == g["ref"]]
                    if oid in refunds and len(matches)==1 and (p := refund_evidence(g, matches[0])):
                        await save(session, oid, rows[oid][0], p)
                        proofs[oid] = p
        if queue:
            queue.checked("exceptions", refunds)
    if queue:
        queue.keep("exceptions", wanted - proofs.keys())
    print("回款特殊单核验", len(free)+len(refunds), "笔，取得凭证", len(proofs), "笔", flush=True)
