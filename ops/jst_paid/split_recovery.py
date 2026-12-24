"""Recover confirmed supply split relationships via the existing order importer."""
import asyncio
from datetime import UTC, datetime
import json
import re
import subprocess
import time

from sqlalchemy import and_, exists, or_, select

BATCH_SIZE = 12
REFERENCE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")


async def candidates(session, scope):
    from app.modules.integration.model import ExternalRecord as E
    from app.modules.order.jst_order_store import JstOrder as O
    from app.modules.order.jst_paid import EXPORT_KIND
    from app.modules.shipment.model import JstShipment as S

    has_refund = exists(select(E.id).where(
        E.system_type == "jushuitan", E.object_type == "order_after_sale",
        E.order_key == S.o_id.cast(E.order_key.type), E.payload["status"].as_string() == "Confirmed",
    ))
    has_order_amount = exists(select(E.id).where(
        E.system_type == "jushuitan", E.object_type == EXPORT_KIND,
        E.external_id == S.o_id.cast(E.external_id.type), E.payload["amount"].as_string().is_not(None),
    ))
    from app.modules.order.pending_sales import KIND
    has_proof = exists(select(E.id).where(
        E.system_type == "jushuitan", E.object_type == KIND,
        E.external_id == S.o_id.cast(E.external_id.type),
        E.payload["source"].as_string() == "split_web",
        E.payload["digest"].as_string() == S.raw_digest))
    stmt = (select(S.o_id, S.shop_id, S.so_id)
            .outerjoin(O, O.order_id == S.o_id)
            .where(*scope, S.status == "Confirmed", S.order_type == "普通订单,供销Plus",
                   S.o_id.is_not(None), O.q_original_order_id.is_(None),
                   or_(O.payload["is_split"].as_boolean().is_(True),
                       and_(O.order_id.is_(None), has_refund, ~has_order_amount, ~has_proof)))
            .distinct())
    return (await session.execute(stmt)).all()


def web_hints(ids, exporter, owner):
    result = subprocess.run(
        ["/usr/sbin/runuser", "-u", owner, "--", "env", "HOME=/var/lib/crm-jst-browser",
         "/usr/bin/node", str(exporter), "--split-references", *map(str, ids)],
        text=True, capture_output=True, timeout=100,
    )
    if result.returncode:
        if "登录已失效" in result.stderr:
            raise RuntimeError("拆单网页需要重新登录")
        raise ValueError("拆单网页范围核验失败")
    rows = json.loads(result.stdout)
    if not isinstance(rows, list):
        raise ValueError("拆单网页回复格式无效")
    wanted = {str(k) for k in ids}
    found = {}
    for row in rows:
        key, original = row["oid"], row["original"]
        if (key not in wanted or int(key) in found or not isinstance(original, str)
                or not REFERENCE.fullmatch(original)):
            raise ValueError("拆单网页原始单号不唯一或不在本批范围")
        found[int(key)] = original
    return found


async def query_groups(references, reader, check):
    if not references:
        return []
    found = {}
    for page_no in range(1, 6):
        check()
        page = await reader(dict(so_ids=sorted(references), page_index=page_no, page_size=100))
        for row in page["items"]:
            key = int(row["order_id"])
            if row.get("online_order_no") not in references or key in found:
                raise ValueError("拆单接口返回了本批之外或重复的订单")
            found[key] = row
        if not page["has_next"]:
            return list(found.values())
    raise ValueError("拆单关系分页未查完")


def matched_groups(rows, anchors):
    from app.modules.order.jst_order_read import with_original_orders
    from app.modules.order.jst_paid import paid_value

    # Only independently corroborated API groups are allowed into the normal
    # importer; an upstream website reference by itself is just a lookup key.
    linked = {int(row["order_id"]): row for row in with_original_orders(rows)}
    result = {}
    for oid, (shop, _) in anchors.items():
        child = linked.get(oid)
        if not child or not child.get("original_order_id"):
            continue
        parent_id = int(child["original_order_id"])
        parent = linked.get(parent_id)
        if (not parent or parent_id == oid or not child.get("is_split")
                or child.get("status") != "Sent"
                or any(r.get("shop_id") != shop or r.get("order_type") != "普通订单,供销Plus"
                       or any(r.get(field) for field in ("unsupported_currency", "is_merge",
                                                         "merged_split", "service_parent_id",
                                                         "payment_conflict"))
                       for r in (child, parent))
                or paid_value(parent.get("amount")) is None):
            continue
        result[oid] = (child, parent)
    return result


async def recover(anchors, *, reader, browser, check, blocked=None):
    target_refs = {ref for _, ref in anchors.values() if ref and REFERENCE.fullmatch(ref)}
    api_rows = await query_groups(target_refs, reader, check)
    if blocked is not None:
        returned = {r["online_order_no"] for r in api_rows}
        blocked.update(k for k, (_, ref) in anchors.items() if ref in returned)
        blocked.update(int(r["order_id"]) for r in api_rows)
    verified = matched_groups(api_rows, anchors)
    missing = anchors.keys() - verified.keys()
    hints = {}
    if missing:
        check(browser=True)
        hints = await asyncio.to_thread(browser, sorted(missing))
        new_refs = set(hints.values()) - target_refs
        web_rows = await query_groups(new_refs, reader, check)
        if blocked is not None:
            returned = {r["online_order_no"] for r in web_rows + api_rows}
            blocked.update(k for k, ref in hints.items() if ref in returned)
            blocked.update(int(r["order_id"]) for r in web_rows)
        if new_refs:
            remaining = {oid: anchors[oid] for oid in hints if oid in missing}
            newly_verified = matched_groups(web_rows, remaining)
            verified.update({oid: pair for oid,pair in newly_verified.items()
                             if pair[0]["online_order_no"] == hints[oid]})
    return verified, hints


async def daily(factory, scope, queue, *, reader, browser, check, payments=None):
    from app.core.config import settings
    from app.modules.order.jst_order_store import import_shipped_orders

    async with factory() as db:
        rows = await candidates(db, scope)
    by_id = {}
    ambiguous = set()
    for oid, shop, ref in rows:
        if oid in by_id and by_id[oid] != (shop, ref):
            ambiguous.add(oid)
        by_id[oid] = (shop, ref)
    for oid in ambiguous:
        by_id.pop(oid)
    ids = queue.schedule("split", by_id)[:BATCH_SIZE]
    if not ids:
        return
    queue.rotate("split", ids)
    anchors = {oid: by_id[oid] for oid in ids}
    captured = datetime.now(UTC)
    # An incomplete or conflicting API group cannot be bypassed with a web log.
    blocked = set()
    groups, hints = await recover(anchors, reader=reader, browser=browser, check=check, blocked=blocked)
    records = {int(row["order_id"]): row for pair in groups.values() for row in pair}
    if records:
        offline_shops = {s.strip() for s in settings.jst_order_offline_shop_ids.split(",") if s.strip()}
        async with factory.begin() as db:
            await import_shipped_orders(db, list(records.values()), captured_at=captured,
                                        offline_shop_ids=offline_shops)
    if payments:
        missing = {oid: ref for oid, ref in hints.items() if oid not in records and oid not in blocked}
        saved = await recover_payments(factory, missing, scope, payments)
        print(f"网页独立付款核实并保存 {saved} 单", flush=True)
    queue.checked("split", ids)
    print(f"拆单核验 {len(ids)} 单，网页找到原始单号 {len(hints)} 单，整组核实 {len(groups)} 单",
          flush=True)


def collect_payments(ids, hints, exporter, owner, check, deadline):
    from app.core.timebase import BUSINESS_TZ
    from app.modules.order.distribution_evidence import read_lines
    from app.modules.order.split_web_payment import evidence
    from pricing import export, ScopeMismatch

    def query(name, args, limit):
        check(browser=True)
        if time.monotonic() + limit >= deadline:
            raise TimeoutError("拆单付款日志留到下次核验")
        proc = subprocess.run(
            ["/usr/sbin/runuser", "-u", owner, "--", "env", "HOME=/var/lib/crm-jst-browser",
             "/usr/bin/node", str(exporter.with_name(name)), *args, *map(str, ids)],
            text=True, capture_output=True, timeout=limit)
        if proc.returncode:
            raise ValueError("拆单网页付款核查未完成")
        return json.loads(proc.stdout)

    visible = query("pending_scope.cjs", ["--sent-split"], 80)
    if not isinstance(visible, list) or sorted(visible) != sorted(map(str, ids)):
        raise ValueError("未确认已发货非合并拆单范围")
    try:
        path, _ = export(ids, deadline - 160)
    except ScopeMismatch as exc:
        raise ValueError("拆单导出不完整，保留续查") from exc
    try:
        lines = read_lines(path, ids)
    finally:
        path.unlink(missing_ok=True)
    created = min(datetime.fromisoformat(str(i["下单时间"])).date()
                  for group in lines.values() for i in group)
    end = datetime.now(BUSINESS_TZ).date()
    if created > end or (end - created).days > 150:
        raise ValueError("超出在线付款日志核验范围")
    logs = query("split_logs.cjs", [created.isoformat(), end.isoformat()], 150)
    if not isinstance(logs, list) or any(not isinstance(log, dict) or not {"time","oid","receipt","owners","amount"} <= log.keys()
            or not isinstance(log["time"], str) or not created <= datetime.fromisoformat(log["time"]).date() <= end for log in logs):
        raise ValueError("拆单付款日志日期不符")
    return evidence(lines, hints, logs)


async def recover_payments(factory, hints, scope, payments):
    from app.modules.order.jst_order_store import JstOrder as O
    from app.modules.shipment.model import JstShipment as S
    from app.modules.order.split_web_payment import save_verified

    if not hints:
        return 0
    async with factory() as db:
        anchors = {}
        for oid, io, digest in await db.execute(select(S.o_id, S.io_id, S.raw_digest)
                .outerjoin(O, O.order_id == S.o_id)
                .where(*scope, S.status == "Confirmed", S.o_id.in_(hints.keys()), O.order_id.is_(None))):
            anchors[oid] = None if oid in anchors else (io, digest)
        ids = sorted(k for k,v in anchors.items() if v)
    if not ids:
        return 0
    proofs = await asyncio.to_thread(payments, ids, hints)
    if not proofs:
        return 0
    saved = 0
    async with factory.begin() as db:
        current = {oid for oid, _, _ in await candidates(db, scope)}
        wanted = set(ids) & current & proofs.keys()
        rows = (await db.scalars(select(S).where(*scope, S.o_id.in_(wanted), S.status == "Confirmed"))).all()
        for row in rows:
            saved += int(await save_verified(db, row, proofs[row.o_id], anchor=anchors[row.o_id]))
    return saved
