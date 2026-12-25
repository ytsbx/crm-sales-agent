"""Recover confirmed supply split relationships via the existing order importer."""
import asyncio
from datetime import UTC, datetime
import json
from pathlib import Path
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


async def query_groups(references, reader, check, *, known_children=None):
    if not references:
        return []
    found = {}
    seen = set()
    for page_no in range(1, 6):
        check()
        page = await reader(dict(so_ids=sorted(references), page_index=page_no, page_size=100))
        for row in page["items"]:
            key = int(row["order_id"])
            if key in seen:
                raise ValueError("拆单接口重复返回同一订单")
            seen.add(key)
            if row.get("online_order_no") not in references:
                # 按原始线上单号查询时，聚水潭可能只回显刚查过的拆分子单。
                # 仅忽略整条相同的子单，不产生父单关联，也不解除付款核验限制。
                if known_children and known_children.get(key) == row:
                    continue
                raise ValueError("拆单接口返回了本批之外的订单")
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


def read_parent_export(path, expected):
    from openpyxl import load_workbook

    book = load_workbook(path, read_only=True, data_only=False)
    seen = set()
    try:
        for sheet in book.worksheets:
            rows = sheet.values
            headers = list(next(rows, ()))
            if headers.count("内部订单号") != 1 or any(
                    headers.count(key) > 1 for key in ("订单状态", "订单类型", "币种")):
                raise ValueError("父单导出表头不明确")
            for row in rows:
                if not any(value is not None for value in row):
                    continue
                fields = dict(zip(headers, row))
                key = str(fields["内部订单号"] or "").strip()
                if (not key.isascii() or not key.isdecimal() or int(key) not in expected
                        or ("订单状态" in fields and fields["订单状态"] not in ("被拆分", "已拆分"))
                        or str(fields.get("币种") or "").strip().upper() not in ("", "CNY", "RMB", "人民币")
                        or any(label in str(fields.get("订单类型") or "") for label in ("退货", "换货", "补发", "合并"))):
                    raise ValueError("父单导出范围或状态不匹配")
                seen.add(int(key))
        if seen != expected:
            raise ValueError("父单导出范围不完整")
    finally:
        book.close()


def web_parent_ids(references, exporter, owner, check, deadline, *, login_error=RuntimeError):
    check(browser=True)
    if time.monotonic() + 215 >= deadline:
        return set()
    proc = subprocess.run(
        ["/usr/sbin/runuser", "-u", owner, "--", "env", "HOME=/var/lib/crm-jst-browser",
         "/usr/bin/node", str(exporter), "--split-parents", *sorted(references)],
        capture_output=True, text=True, timeout=180,
    )
    if proc.returncode:
        if "登录已失效" in proc.stderr or "短信验证" in proc.stderr:
            raise login_error("聚水潭网页父单导出需要重新登录或短信验证")
        if "导出冷却中" in proc.stderr:
            return set()
        raise ValueError("网页父单范围或导出未通过核验")
    result = json.loads(proc.stdout)
    ids = result.get("ids")
    if ids == [] and not result.get("target"):
        return set()
    if (not isinstance(ids, list) or not 1 <= len(ids) <= len(references)
            or any(not isinstance(key, str) or not re.fullmatch(r"[1-9][0-9]{0,15}", key) for key in ids)
            or len(set(ids)) != len(ids) or not isinstance(result.get("target"), str)):
        raise ValueError("网页父单导出回执不完整")
    path = Path(result["target"])
    if (path.parent != Path("/var/lib/crm-jst-browser/exports")
            or not re.fullmatch(r"订单_[\d_]+\.xlsx", path.name) or path.is_symlink()):
        raise ValueError("网页父单导出文件路径异常")
    expected = set(map(int, ids))
    try:
        read_parent_export(path, expected)
    finally:
        path.unlink(missing_ok=True)
    return expected


async def verify_exported_parents(ids, children, hints, reader, check):
    if not ids:
        return {}
    if set(ids) & children.keys():
        raise ValueError("网页选中的父单与子单编号重叠")
    parents = {}
    ordered = sorted(ids)
    for offset in range(0, len(ordered), 6):
        batch = ordered[offset:offset+6]
        check()
        page = await reader({"verify_o_ids": batch})
        if page.get("checked_ids") != batch or page.get("has_next") is not False:
            raise ValueError("父单未完成内部单号复查")
        for row in page["items"]:
            key = int(row["order_id"])
            if key not in batch or key in parents:
                raise ValueError("父单内部单号复查返回范围异常")
            parents[key] = row
    result = {}
    for oid, child in children.items():
        matches = [p for p in parents.values()
                   if p.get("online_order_no") == hints[oid] and p.get("shop_id") == child.get("shop_id")]
        if len(matches) != 1:
            continue
        # The website explicitly maps the child to the original online reference.
        # Check the original payment identity independently, preserving the child's own number.
        probe = dict(child, online_order_no=hints[oid], original_order_id=None)
        pair = matched_groups([probe, *matches], {oid: (child["shop_id"], hints[oid])}).get(oid)
        if pair:
            result[oid] = (dict(child, original_order_id=pair[0]["original_order_id"], split_checked=True), pair[1])
    return result


async def recover(anchors, *, reader, browser, check, blocked=None, parent_search=None):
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
        known_children = {}
        for row in api_rows:
            oid = int(row["order_id"])
            if (hints.get(oid) and oid in missing
                    and anchors[oid] == (row.get("shop_id"), row.get("online_order_no"))
                    and row.get("is_split") is True and row.get("status") == "Sent"
                    and row.get("order_type") == "普通订单,供销Plus"
                    and not any(row.get(k) for k in ("is_merge", "merged_split", "unsupported_currency"))):
                known_children[oid] = row
        web_rows = await query_groups(new_refs, reader, check, known_children=known_children)
        if blocked is not None:
            returned = {r["online_order_no"] for r in web_rows + api_rows}
            blocked.update(k for k, ref in hints.items() if ref in returned)
            blocked.update(int(r["order_id"]) for r in web_rows)
        if new_refs:
            remaining = {oid: anchors[oid] for oid in hints if oid in missing}
            newly_verified = matched_groups(web_rows, remaining)
            verified.update({oid: pair for oid,pair in newly_verified.items()
                             if pair[0]["online_order_no"] == hints[oid]})
        if parent_search:
            # Existing API rows for that same shop and reference are reviewed by
            # normal matching. Do not override competing or incomplete parent evidence.
            children = {oid: row for oid, row in known_children.items()
                        if oid not in verified and not any(
                            not p.get("is_split") and p.get("shop_id") == row.get("shop_id")
                            and p.get("online_order_no") == hints[oid] for p in web_rows + api_rows)}
            if children:
                ids = await asyncio.to_thread(parent_search, {hints[oid] for oid in children})
                linked = await verify_exported_parents(ids, children, hints, reader, check)
                print(f"网页父单筛选 {len(children)} 笔，导出 {len(ids)} 笔，已核验 {len(linked)} 笔", flush=True)
                verified.update(linked)
    return verified, hints


async def daily(factory, scope, queue, *, reader, browser, check, payments=None, parent_search=None):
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
    groups, hints = await recover(anchors, reader=reader, browser=browser, check=check,
                                  blocked=blocked, parent_search=parent_search)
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
