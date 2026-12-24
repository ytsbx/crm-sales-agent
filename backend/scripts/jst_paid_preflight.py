"""Verify missing supply payments against JST before opening any browser."""
import asyncio
import json
import os
from pathlib import Path
from app.modules.order import jst_order_read
from datetime import UTC, datetime
from openpyxl import load_workbook

from sqlalchemy import select, or_

from app.core.config import settings
from app.core.database import SessionLocal
from app.modules.order.jst_order_read import business_channel, service_order_filter
from app.modules.order.jst_order_store import JstOrder, import_shipped_orders
from app.modules.order.jst_paid import paid_value, exported_supply_totals
from app.modules.shipment.model import JstShipment
# Standalone systemd runs do not import the API router. Register the order FK target before flushing.
from app.modules.quote import model as _quote_model  # noqa: F401


class RelayConnectTimeout(ValueError):
    """SSH failed before an order query could reach the relay."""


def relay_connect_timeout(stderr):
    return bool(stderr) and (
        stderr.startswith(b"Connection timed out during banner exchange") or
        (stderr.startswith(b"ssh: connect to host ") and stderr.strip().endswith(b"Connection timed out"))
    )


async def read_page(params, *, after_sales=False):
    helper = Path(jst_order_read.__file__)
    process = await asyncio.create_subprocess_exec(
        settings.jst_product_reader_python, str(helper), settings.jst_product_bridge_root,
        json.dumps(params), *(("--after-sales",) if after_sales else ()),
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        env={k: v for k, v in os.environ.items() if k in ("PATH", "LANG", "LC_ALL", "TZ")},
    )
    try:
        stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=30)
    except BaseException:
        if process.returncode is None:
            process.kill()
        await process.wait()
        raise
    if process.returncode and not stdout and relay_connect_timeout(stderr):
        raise RelayConnectTimeout("聚水潭转发连接超时")
    if process.returncode or len(stdout) > 2_000_000:
        raise ValueError("聚水潭订单页读取失败，未导入本批")
    return json.loads(stdout)


def validate_web_scope(path, expected, replacements=()):
    """Reject mixed sales and service exports before using any payment amount."""
    workbook = load_workbook(path, read_only=True, data_only=True)
    seen = set()
    try:
        for sheet in workbook.worksheets:
            rows = sheet.values
            headers = list(next(rows, ()))
            if headers.count("内部订单号") != 1:
                raise ValueError("导出缺少唯一订单号列")
            for values in rows:
                if not any(values):
                    continue
                data = dict(zip(headers, values))
                key = str(data.get("内部订单号") or "").strip()
                kind = str(data.get("订单类型") or "")
                status = str(data.get("订单状态") or "").strip()
                if (not key.isascii() or not key.isdecimal() or int(key) not in expected
                        or any(t in kind for t in ("换货", "退货", "拆单", "合并"))
                        or ("补发" in kind and int(key) not in replacements)
                        or (int(key) in replacements and kind and "补发" not in kind)
                        or status in {"作废", "取消", "已取消", "已合并", "已拆分", "已拆单", "已作废"}
                        or str(data.get("币种") or "").strip().upper() not in ("", "CNY", "RMB", "人民币")):
                    raise ValueError("网页订单范围、类型或币种异常")
                seen.add(int(key))
        if seen != set(expected):
            raise ValueError("网页订单缺失")
    finally:
        workbook.close()


async def unresolved(ids, *, cached=None):
    """Check both amounts even before CRM customer assignment."""
    if not ids:
        return {}
    async with SessionLocal() as session:
        rows = (await session.execute(
            select(JstShipment.o_id, JstShipment.so_id, JstOrder.payload)
            .outerjoin(JstOrder, JstOrder.order_id == JstShipment.o_id)
            .where(JstShipment.status == 'Confirmed', JstShipment.io_date.is_not(None),
                   JstShipment.order_type.contains('供销'), JstShipment.o_id.in_(ids),
                   or_(~service_order_filter(JstShipment.order_type),
                       JstShipment.order_type.contains("补发订单") &
                       (JstShipment.pay_amount.is_(None) | (JstShipment.pay_amount >= 0))))
        )).all()
        known = await exported_supply_totals(session, set(ids))
    result = {}
    for oid, number, payload in rows:
        snapshot = payload or {}
        if snapshot.get('unsupported_currency') or snapshot.get('currency') not in (None, '', 'CNY', 'RMB'):
            raise ValueError('仅支持人民币，已停止本批补查')
        paid, due = known.get(oid, (None, None))
        if ((paid is not None or paid_value(snapshot.get('paid_amount')) is not None)
                and (due is not None or paid_value(snapshot.get('amount')) is not None)):
            continue
        if excluded(snapshot):
            # 子单金额不能证明原单应付，交由原单关系同步处理。
            continue
        if cached is not None:
            cached[oid] = (snapshot, {field for field, value in (("amount", due), ("paid_amount", paid))
                                      if value is not None})
        result.setdefault(oid, set())
        if number:
            result[oid].add(number)
    return result


def excluded(row):
    return (row.get("payment_conflict") or row.get("is_split") or row.get("original_order_id")
            or row.get("status") in ("Split", "Merged", "Delete", "Cancelled", "SentCancelled"))


def merge_amounts(found, extra):
    for oid, item in extra.items():
        previous = found.get(oid, {})
        if not previous:
            found[oid] = item
            continue
        if excluded(previous) or excluded(item):
            raise ValueError("订单状态或拆单关系发生变化，停止本批")
        for field in ("paid_amount", "amount"):
            value = previous.get(field)
            if value is not None:
                if item.get(field) is not None and paid_value(value) != paid_value(item[field]):
                    raise ValueError("订单金额冲突")
                item[field] = value
        found[oid] = item


async def lookup(params, wanted, check):
    """An incomplete response is an error, never proof of missing payment."""
    found = {}
    for page in range(1, 21):
        check()
        for attempt in range(3):
            try:
                response = await read_page({**params, 'page_index': page, 'page_size': 100})
                break
            except RelayConnectTimeout as exc:
                if page != 1:
                    raise ValueError("订单接口分页未完成，禁止转网页") from exc
                raise
            except ValueError as exc:
                if attempt == 2 or "订单页读取失败" not in str(exc):
                    raise
                await asyncio.sleep(3 * (attempt + 1))
                check()
        if 'verify_o_ids' in params and (response.get("checked_ids") != params["verify_o_ids"] or response["has_next"]):
            raise ValueError("逐单核对未完成")
        items = response['items']
        if type(response['has_next']) is not bool or not isinstance(items, list) or (not items and response['has_next']):
            raise ValueError('订单接口分页异常')
        for row in items:
            oid = int(row['order_id'])
            if oid not in wanted:
                if 'o_ids' in params or 'o_id' in params or 'verify_o_ids' in params:
                    raise ValueError('内部订单号查询返回范围异常')
                continue
            if row.get('unsupported_currency') or row.get('currency') not in (None, '', 'CNY', 'RMB'):
                raise ValueError('仅支持人民币，已停止本批补查')
            if row.get("invalid_payment_fields"):
                raise ValueError("订单金额格式异常")
            amount = paid_value(row.get('paid_amount'))
            due = paid_value(row.get('amount'))
            if (amount is None and row.get('paid_amount') is not None) or (due is None and row.get('amount') is not None):
                if "补发订单" in (row.get("order_type") or "") and due is None:
                    found[oid] = dict(row, payment_conflict=True)
                    continue
                raise ValueError('订单金额格式异常')
            if amount is None and due is None and not excluded(row):
                continue
            if oid in found and (amount, due) != (paid_value(found[oid].get('paid_amount')), paid_value(found[oid].get('amount'))):
                raise ValueError('同一订单实付金额冲突')
            found[oid] = row
        if not response['has_next']:
            return found
    raise ValueError('订单接口分页未完成，禁止转网页')


async def split_snapshots(session, found, missing, shops):
    """Recover missing source rows only. The board still checks siblings before counting."""
    candidates = {}
    for oid, row in found.items():
        if (row.get("is_split") is True and row.get("status") == "Sent"
                and not any(row.get(k) for k in ("original_order_id", "service_parent_id", "merged_split",
                                                 "is_merge", "payment_conflict", "unsupported_currency"))
                and row.get("currency") in (None, "", "CNY")
                and row.get("source_group") and row.get("split_receipt") and row.get("split_tracking")
                and row.get("online_order_no") in missing[oid] and row.get("shop_id")
                and business_channel(row, shops) == "供销分销"
                and {v.strip() for v in row["order_type"].split(",")} == {"普通订单", "供销Plus"}
                and paid_value(row.get("amount")) is not None
                and paid_value(row["amount"]) == paid_value(row.get("paid_amount"))):
            candidates[oid] = row
    if not candidates:
        return []
    receipts = [r["split_receipt"] for r in candidates.values()]
    tracking = [r["split_tracking"] for r in candidates.values()]
    taken = set()
    for oid, receipt, number in await session.execute(select(
            JstOrder.order_id, JstOrder.q_split_receipt, JstOrder.payload["split_tracking"].as_string()
    ).where(or_(JstOrder.order_id.in_(candidates.keys()), JstOrder.q_split_receipt.in_(receipts),
                JstOrder.payload["split_tracking"].as_string().in_(tracking)))):
        taken.add(oid)
        for key, row in candidates.items():
            if receipt == row["split_receipt"] or number == row["split_tracking"]:
                taken.add(key)
    matches = {}
    for ship in await session.scalars(select(JstShipment).where(
            JstShipment.status == "Confirmed", JstShipment.io_date.is_not(None),
            or_(JstShipment.o_id.in_(candidates.keys()), JstShipment.q_l_id.in_(tracking)))):
        number = str((ship.raw or {}).get("l_id") or "")
        if number in tracking:
            matches.setdefault(number, []).append(ship)
    verified = []
    for oid, row in candidates.items():
        number = row["split_tracking"]
        slips = matches.get(number, [])
        if (oid in taken or receipts.count(row["split_receipt"]) != 1 or tracking.count(number) != 1
                or len(slips) != 1):
            continue
        ship = slips[0]
        if (ship.o_id == oid and str(ship.shop_id) == str(row["shop_id"])
                and ship.so_id == row["online_order_no"]
                and {v.strip() for v in (ship.order_type or "").split(",")} == {"普通订单", "供销Plus"}
                and (ship.pay_amount is None or ship.pay_amount == paid_value(row["amount"]))):
            verified.append(row)
    return verified


async def browser_candidates(ids, *, persist=True, check=lambda: None, reuse_client=False, offline_web=None):
    """Recheck every candidate, including explicit CLI IDs. Zero is a valid payment."""
    cached = {}
    missing = await unresolved(ids, cached=cached)
    candidates = set()
    keys = sorted(missing)
    shops = {s.strip() for s in settings.jst_order_offline_shop_ids.split(',') if s.strip()}
    for start in range(0, len(keys), 100):
        group = keys[start:start + 100]
        captured = datetime.now(UTC)
        try:
            found = await lookup({'o_ids': group}, set(group), check)
        except RelayConnectTimeout:
            # Only a first-page transport failure is eligible. No partial API results.
            if offline_web is None:
                raise
            offline_web.update(group)
            candidates.update(group)
            continue

        def needs_lookup(oid):
            row = found.get(oid, {})
            snapshot, exported = cached.get(oid, ({}, ()))
            return not excluded(row) and any(
                field not in exported and paid_value(snapshot.get(field)) is None and row.get(field) is None
                for field in ("paid_amount", "amount")
            )

        remaining = {oid for oid in group if needs_lookup(oid)}
        numbers = sorted({num for oid in remaining for num in missing[oid]})
        for offset in range(0, len(numbers), 20):
            extra = await lookup({'so_ids': numbers[offset:offset + 20]}, remaining, check)
            merge_amounts(found, extra)
        # 批量接口可能漏单。网页兜底前按内部单号逐笔复核，异常一律向上抛出。
        # 两个单号一组，等待同组全部返回；任何失败都不得触发网页导出。
        singles = [oid for oid in group if needs_lookup(oid)]
        if reuse_client:
            for offset in range(0, len(singles), 10):
                part = singles[offset:offset + 10]
                merge_amounts(found, await lookup({"verify_o_ids": part}, set(part), check))
            singles = []
        for offset in range(0, len(singles), 2):
            results = await asyncio.gather(*(
                lookup({"o_id": oid}, {oid}, check) for oid in singles[offset:offset + 2]
            ), return_exceptions=True)
            for extra in results:
                if isinstance(extra, BaseException):
                    raise extra
                merge_amounts(found, extra)
        found_for_import = [item for item in found.values() if not excluded(item)]
        if persist and any(r.get("is_split") for r in found.values()):
            async with SessionLocal.begin() as session:
                splits = await split_snapshots(session, found, missing, shops)
                if splits:
                    await import_shipped_orders(session, splits, captured_at=captured, offline_shop_ids=shops)
        if found_for_import and persist:
            if any(business_channel(row, shops) != '供销分销' for row in found_for_import):
                raise ValueError('订单渠道与供销出库不符，停止本批')
            for row in found_for_import:
                snapshot, _ = cached.get(int(row["order_id"]), ({}, ()))
                for field in ("amount", "paid_amount"):
                    if row.get(field) is None and paid_value(snapshot.get(field)) is not None:
                        row[field] = snapshot[field]
            async with SessionLocal.begin() as session:
                await import_shipped_orders(session, found_for_import, captured_at=captured, offline_shop_ids=shops)
        remaining = {oid for oid in group if needs_lookup(oid)}
        if offline_web is not None:
            # 网页金额能证明应付，但接口未返回订单时，还需确认它不是拆合单。
            offline_web.update(oid for oid in remaining if oid not in found and not cached.get(oid, ({}, ()))[0])
        candidates.update(remaining)
    # The scheduled sync may have filled a gap while we were reading the API.
    return sorted(await unresolved(candidates))


async def refresh_receivable_evidence(ids, *, check=lambda: None):
    """Refresh missing offline receipts and independently verifiable split evidence only."""
    from app.modules.order.jst_order_read import service_kind
    shops = {s.strip() for s in settings.jst_order_offline_shop_ids.split(',') if s.strip()}
    async with SessionLocal() as session:
        rows = (await session.execute(select(
            JstShipment.o_id, JstShipment.shop_id, JstShipment.shop_name,
            JstShipment.order_type, JstOrder.payload,
        ).outerjoin(JstOrder, JstOrder.order_id == JstShipment.o_id).where(
            JstShipment.status == 'Confirmed', JstShipment.io_date.is_not(None),
            JstShipment.o_id.in_(ids)
        ))).all()
    candidates = {}
    for oid, shop, name, kind, payload in rows:
        data = payload or {}
        if data.get("original_order_id") or data.get("unsupported_currency"):
            continue
        if service_kind(kind):
            if (service_kind(kind) == "补发订单" and not data.get("replacement_only")
                    and data.get("amount") is not None and paid_value(data["amount"]) is None):
                candidates[oid] = (str(shop), "replacement")
            continue
        if data.get("is_split"):
            if "供销" in (kind or "") and not data.get("split_receipt"):
                candidates[oid] = (str(shop), True)
        elif not data and (str(shop) in shops or (name or "").strip().startswith("线下批发")):
            candidates[oid] = (str(shop), False)
    keys = sorted(candidates)
    changed = 0
    for offset in range(0, len(keys), 100):
        batch = keys[offset:offset + 100]
        captured = datetime.now(UTC)
        records = await lookup({"o_ids": batch}, set(batch), check)
        async with SessionLocal.begin() as session:
            for oid, item in records.items():
                shop, split = candidates[oid]
                if split == "replacement":
                    if not item.get("replacement_only") or item.get("shop_id") != shop:
                        continue
                    order = await session.get(JstOrder, oid, with_for_update=True)
                    old = order.payload if order else {}
                    if (not old.get("replacement_only") and not old.get("original_order_id")
                            and all(old.get(k) == item.get(k) for k in (
                                "amount", "paid_amount", "free_amount", "shop_id", "status", "order_type",
                                "freight", "service_parent_id", "service_case_id"))):
                        order.payload = {**old, "replacement_only": True}
                        changed += 1
                    continue
                if (item.get("status") != "Sent" or service_kind(item.get("order_type"))
                        or item.get("shop_id") != shop or bool(item.get("is_split")) != split
                        or item.get("amount") is None or item.get("paid_amount") is None):
                    continue
                if not split:
                    if business_channel(item, shops) != "线下批发":
                        continue
                    if await session.get(JstOrder, oid) is None:
                        result = await import_shipped_orders(session, [item], captured_at=captured, offline_shop_ids=shops)
                        changed += result["changed"]
                    continue
                if not item.get("split_receipt") or business_channel(item, shops) != "供销分销":
                    continue
                order = await session.get(JstOrder, oid, with_for_update=True)
                old = order.payload if order else {}
                if (not old.get("is_split") or old.get("original_order_id") or old.get("split_receipt")
                        or str(old.get("shop_id")) != shop or old.get("status") != "Sent"
                        or any(paid_value(old.get(k)) != paid_value(item[k]) for k in ("amount", "paid_amount"))):
                    continue
                order.payload = {**old, **{k: item.get(k) for k in (
                    "split_receipt", "split_tracking", "source_group", "merged_split")}}
                changed += 1
    return changed


async def refresh_split_tracking(ids, *, check=lambda: None):
    """Recover only absent waybills from an exact outbound ID and matching paid split."""
    from app.modules.shipment.service import _digest, _read_page_default
    async with SessionLocal() as session:
        rows = (await session.execute(select(
            JstShipment.io_id, JstShipment.o_id, JstShipment.shop_id,
            JstOrder.payload["split_tracking"].as_string(),
        ).join(JstOrder, JstOrder.order_id == JstShipment.o_id).where(
            JstShipment.o_id.in_(ids), JstShipment.status == "Confirmed",
            JstShipment.order_type.contains("供销"), ~service_order_filter(JstShipment.order_type),
            JstShipment.io_date.is_not(None), JstShipment.raw["l_id"].as_string().is_(None),
            JstOrder.payload["split_receipt"].as_string().is_not(None),
            JstOrder.payload["original_order_id"].as_string().is_(None),
            JstOrder.payload["is_split"].as_boolean().is_(True),
        ))).all()
    wanted = {int(io): (oid, str(shop), tracking) for io, oid, shop, tracking in rows if tracking}
    keys = sorted(wanted)
    changed = 0
    for offset in range(0, len(keys), 50):
        batch = keys[offset:offset+50]
        check()
        response = await _read_page_default(dict(io_ids=batch, page_index=1))
        if response.get("page") != 1 or response.get("has_next") is not False:
            raise ValueError("出库单分页不完整")
        seen = set()
        async with SessionLocal.begin() as session:
            for item in response["records"]:
                io = int(item["io_id"])
                if io not in batch or io in seen:
                    raise ValueError("出库单范围异常")
                seen.add(io)
                oid, shop, tracking = wanted[io]
                if (item.get("status") != "Confirmed" or str(item.get("o_id")) != str(oid)
                        or str(item.get("shop_id")) != shop or str(item.get("l_id") or "") != tracking
                        or item.get("currency") not in (None, "", "CNY", "RMB")):
                    continue
                slip = await session.scalar(select(JstShipment).where(
                    JstShipment.io_id == io, JstShipment.o_id == oid, JstShipment.shop_id == shop,
                    JstShipment.status == "Confirmed").with_for_update())
                if slip and not (slip.raw or {}).get("l_id"):
                    slip.raw = {**(slip.raw or {}), "l_id": tracking}
                    slip.raw_digest = _digest(slip.raw)
                    changed += 1
    return changed
