"""聚水潭订单状态增量同步（订单中心尽量实时）。

订单表 jst_orders 原先只有一次性快照：聚水潭那边的状态变了（问题单转已发货、
取消、付款变化），CRM 一直挂着旧状态。这里按「修改时间」窗口把最近改过的单
拉回来 upsert：

定时任务每 N 分钟跑一次（jst_order_sync_minutes），页面读取不触发同步。

窗口默认回看 60 分钟，避免进程重启造成的空档；聚水潭单次时间窗上限 7 天。
"""
import asyncio
from datetime import UTC, datetime, timedelta
import logging
import time

from sqlalchemy import exists, func, or_, select
from sqlalchemy.orm import aliased

from app.core.config import settings
from app.core.database import SessionLocal
from app.core.errors import AppError, ErrorCode
from app.core.timebase import BUSINESS_TZ
from app.modules.erp.collection import _claim_cursor, _lock_owned_cursor, get_or_create_cursor
from app.modules.order.jst_after_sales import import_after_sales
from app.modules.product.sync_alerts import report_sync
from app.modules.order.jst_order_read import ORDER_WEB_BROWSER_MAX_IDS, with_original_orders
from app.modules.order.jst_order_store import (
    JstOrder, confirmed_outbound_filters, import_shipped_orders, original_order_id, read_page,
)
from app.modules.shipment.model import JstShipment

logger = logging.getLogger(__name__)

#: 进程内记住上次成功同步的时刻：重启后第一轮把中间的空档一起补上
_last_success_at: datetime | None = None
_quote_cursor = 0
_missing_order_cursor = 0
_supply_cursor = 0
_web_order_cursor = 0
_sync_lock = asyncio.Lock()
# Only supplementary ID searches use this cooldown. Modified orders bypass it.
_recent_misses: dict[int, float] = {}


def _cooling_ids():
    now = time.monotonic()
    for oid in list(_recent_misses):
        if _recent_misses[oid] <= now:
            del _recent_misses[oid]
    return tuple(_recent_misses)


def _remember_miss(oid: int) -> None:
    if len(_recent_misses) >= 300:
        del _recent_misses[next(iter(_recent_misses))]
    _recent_misses[oid] = time.monotonic() + 3600


def _sync_window(now: datetime) -> tuple[datetime, datetime]:
    """本次同步的时间窗（北京时间，聚水潭接口只认本地时间字符串）。"""
    begin = now - timedelta(minutes=settings.jst_order_sync_lookback_minutes)
    if _last_success_at is not None:
        # 多留 2 分钟重叠，防止两次窗口边界上的单被漏掉
        begin = min(now, _last_success_at) - timedelta(minutes=2)
    earliest = now - timedelta(days=7)  # 聚水潭接口单次时间窗上限
    return max(begin, earliest), now


async def _fetch_missing_quote_orders(shops: set[str]) -> int:
    """给已有 CRM 核实回执、但本地还没有快照的订单补建快照（含未出库单）。"""
    from sqlalchemy import BigInteger, cast
    from app.core.audit import AuditLog
    from app.modules.quote.jst_order_submit import VERIFIED

    ref = AuditLog.after_data["order_id"].as_string()
    async with SessionLocal() as session:
        rows = (await session.execute(select(AuditLog.business_id, AuditLog.after_data).where(
            AuditLog.business_type == "quote", AuditLog.action == VERIFIED, ref.is_not(None),
            ~exists(select(JstOrder.order_id).where(JstOrder.order_id == cast(ref, BigInteger))),
        ).order_by(AuditLog.id.desc()).limit(50))).all()
    ids = sorted({int(record["order_id"]) for _, record in rows if str(record.get("order_id") or "").isdecimal()})
    if not ids:
        return 0
    records = {}
    for page in range(1, 4):
        response = await read_page({"o_ids": ids, "page_index": page, "page_size": 100})
        for row in response["items"]:
            records[int(row["order_id"])] = row
        if not response["has_next"]:
            break
    if not records:
        return 0
    async with SessionLocal.begin() as session:
        return (await import_shipped_orders(
            session, list(records.values()), captured_at=datetime.now(UTC), offline_shop_ids=shops,
        ))["changed"]


_SUPPLY_BATCH = 300
_SUPPLY_OFFICIAL_BATCH = 100


def _buyer_number(value):
    text = str(value if value is not None else "").strip()
    if text.isascii() and text.isdecimal():
        number = int(text)
        if 0 < number < 2**63:
            return number
    return None


async def _fill_buyers_from_shipments(rows: list[dict]) -> None:
    """供销网页接口不返回内部买家编号；用同单已确认出库记录补齐，不推测。"""
    missing = [int(row["order_id"]) for row in rows if not row.get("buyer_id")]
    if not missing:
        return
    async with SessionLocal() as session:
        pairs = (await session.execute(
            select(JstShipment.o_id, JstShipment.buyer_id)
            .where(JstShipment.o_id.in_(missing)).order_by(JstShipment.id)
        )).all()
    buyers = {}
    for oid, buyer in pairs:
        number = _buyer_number(buyer)
        if number:
            buyers.setdefault(int(oid), number)
    for row in rows:
        if not row.get("buyer_id") and int(row["order_id"]) in buyers:
            row["buyer_id"] = buyers[int(row["order_id"])]


# 实测线上单号 25 个会被拒，内部编号可一次查 100 个。
_MISSING_ORDER_BATCH = 100
_SO_CHUNK = 20
_SO_MAX_PAGES = 5


def _usable_supply_rows(records: list[dict]) -> list[dict]:
    """只接收正式接口/网页返回的供销Plus人民币行，不完整或外币留待后续重试/拒绝。"""
    return [r for r in records if "供销Plus" in (r.get("order_type") or "")
            and not r.get("unsupported_currency") and r.get("currency") in (None, "", "RMB", "CNY")]


async def _fetch_by_so_ids(online_nos: list[str], target_ids: set[int]) -> list[dict]:
    """按线上单号批量走正式订单接口；只有完整分页才建立拆单父子关系。"""
    numbers = sorted({str(value).strip() for value in online_nos if str(value or "").strip()})
    records = {}
    failures = 0
    pages_left = 15
    for offset in range(0, len(numbers), _SO_CHUNK):
        if failures >= 2 or not pages_left:
            break
        chunk = numbers[offset:offset + _SO_CHUNK]
        chunk_set = set(chunk)
        group = []
        complete = False
        for page in range(1, min(pages_left, _SO_MAX_PAGES) + 1):
            pages_left -= 1
            try:
                response = await read_page({"so_ids": chunk, "page_index": page, "page_size": 100})
            except (ValueError, TimeoutError):
                failures += 1
                break
            group.extend(row for row in response["items"]
                         if str(row.get("online_order_no") or "").strip() in chunk_set
                         or int(row["order_id"]) in target_ids)
            if not response["has_next"]:
                group = with_original_orders(group)
                complete = True
                break
        if not complete or len({int(r["order_id"]) for r in group}) != len(group):
            logger.warning("线上单号批查未完整返回，转内部编号补查")
            continue
        for row in group:
            records[int(row["order_id"])] = row
    return list(records.values())


async def _fetch_missing_supply(shops: set[str]) -> int:
    """供销Plus缺快照补查：线上单号正式接口优先，内部编号次之，网页只兜底。"""
    global _supply_cursor
    previous_cursor = _supply_cursor
    async with SessionLocal() as session:
        batches = (await session.execute(
            select(JstShipment.o_id,
                   func.min(func.nullif(func.trim(JstShipment.so_id), "")).label("online_no"))
            .where(*confirmed_outbound_filters(), JstShipment.order_type.contains("供销Plus"),
                   JstShipment.o_id > _supply_cursor, JstShipment.o_id.not_in(_cooling_ids()),
                   ~exists(select(JstOrder.order_id).where(JstOrder.order_id == JstShipment.o_id)))
            .group_by(JstShipment.o_id).order_by(JstShipment.o_id).limit(_SUPPLY_BATCH)
        )).all()
    ids = [int(oid) for oid, _ in batches]
    online_nos = sorted({str(no).strip() for _, no in batches if no and str(no).strip()})
    _supply_cursor = ids[-1] if len(ids) == _SUPPLY_BATCH else 0
    if not ids:
        return 0
    captured = datetime.now(UTC)
    collected = []
    if online_nos:
        try:
            collected.extend(_usable_supply_rows(
                await _fetch_by_so_ids(online_nos, set(ids))
            ))
        except (ValueError, TimeoutError):
            logger.warning("供销线上单号批量查询失败，转内部编号或网页补查", exc_info=True)
    found = {int(row["order_id"]) for row in collected}
    remaining = [oid for oid in ids if oid not in found]
    if remaining:
        official_ids = remaining[:_SUPPLY_OFFICIAL_BATCH]
        response = await read_page({"o_ids": official_ids, "page_index": 1, "page_size": 100})
        rows = response["items"]
        received = [int(r["order_id"]) for r in rows]
        if (response["has_next"] or len(set(received)) != len(rows)
                or not set(received).issubset(set(official_ids))):
            raise ValueError("供销原单批查返回不完整或单号不符")
        collected.extend(_usable_supply_rows(rows))
        found.update(int(row["order_id"]) for row in collected)
        remaining = [oid for oid in remaining if oid not in found]
    if remaining and settings.jst_supply_browser_fallback_enabled:
        try:
            web = await read_page({"supply_browser_o_ids": remaining}, timeout=50)
        except Exception:
            logger.warning("供销订单网页补查失败，保留本批进度，稍后重试", exc_info=True)
            _supply_cursor = previous_cursor
            web = None
        if web is not None:
            if web.get("deferred"):
                logger.info("供销订单网页补查暂跳过：%s", web["deferred"])
                _supply_cursor = previous_cursor
            elif web.get("error"):
                logger.warning("供销订单网页补查失败：%s", web["error"])
                _supply_cursor = previous_cursor
            else:
                web_rows = web.get("items") or []
                received_web = [int(r["order_id"]) for r in web_rows]
                if (web.get("has_next") or len(set(received_web)) != len(web_rows)
                        or not set(received_web).issubset(set(remaining))):
                    logger.warning("供销订单网页补查返回不完整或单号不符")
                    _supply_cursor = previous_cursor
                else:
                    collected.extend(_usable_supply_rows(web_rows))
    collected = list({int(row["order_id"]): row for row in collected}.values())
    if not collected:
        return 0
    await _fill_buyers_from_shipments(collected)
    async with SessionLocal.begin() as session:
        return (await import_shipped_orders(
            session, collected, captured_at=captured, offline_shop_ids=shops,
        ))["changed"]


_WEB_ORDER_BATCH = ORDER_WEB_BROWSER_MAX_IDS


async def _fetch_missing_web_orders(shops: set[str]) -> int:
    """补齐真正缺快照的非供销Plus订单：正式订单接口优先，查不到走已登录订单页兜底。

    这条路径直接按「还没有 jst_orders 快照」选单，不和不完整老快照刷新队列抢游标，
    因此拼多多/天猫等标准订单接口不返回的历史缺单不用再排几万条队。
    """
    global _web_order_cursor
    previous_cursor = _web_order_cursor
    async with SessionLocal() as session:
        batches = (await session.scalars(
            select(JstShipment.o_id)
            .where(*confirmed_outbound_filters(),
                   ~func.coalesce(JstShipment.order_type, "").contains("供销Plus"),
                   JstShipment.o_id > _web_order_cursor,
                   JstShipment.o_id.not_in(_cooling_ids()),
                   ~exists(select(JstOrder.order_id).where(JstOrder.order_id == JstShipment.o_id)))
            .group_by(JstShipment.o_id).order_by(JstShipment.o_id).limit(_WEB_ORDER_BATCH)
        )).all()
    ids = [int(oid) for oid in batches]
    _web_order_cursor = ids[-1] if len(ids) == _WEB_ORDER_BATCH else 0
    if not ids:
        return 0
    captured = datetime.now(UTC)
    collected = []
    try:
        response = await read_page({"o_ids": ids, "page_index": 1, "page_size": 100})
        rows = response.get("items") or []
        received = [int(row["order_id"]) for row in rows]
        if (response.get("has_next") or len(set(received)) != len(rows)
                or not set(received).issubset(set(ids))):
            raise ValueError("网页订单补查正式接口返回不完整或单号不符")
        collected.extend(rows)
    except Exception:
        logger.warning("网页订单补查正式接口查询失败，转订单页兜底", exc_info=True)
    found = {int(row["order_id"]) for row in collected}
    remaining = [oid for oid in ids if oid not in found]
    if remaining and settings.jst_order_web_fallback_enabled:
        try:
            web = await read_page({"order_web_o_ids": remaining}, timeout=85)
        except Exception:
            logger.warning("网页订单兜底查询失败，保留游标稍后重试", exc_info=True)
            _web_order_cursor = previous_cursor
            web = None
        if web is not None:
            if web.get("deferred"):
                logger.info("网页订单兜底暂跳过：%s", web["deferred"])
                _web_order_cursor = previous_cursor
            elif web.get("error"):
                logger.warning("网页订单兜底失败：%s", web["error"])
                _web_order_cursor = previous_cursor
            else:
                web_rows = web.get("items") or []
                received_web = [int(row["order_id"]) for row in web_rows]
                if (web.get("has_next") or len(set(received_web)) != len(web_rows)
                        or not set(received_web).issubset(set(remaining))):
                    logger.warning("网页订单兜底返回不完整或单号不符")
                    _web_order_cursor = previous_cursor
                else:
                    collected.extend(web_rows)
                    matched = set(received_web)
                    for oid in remaining:
                        if oid not in matched:
                            _remember_miss(oid)
    collected = list({int(row["order_id"]): row for row in collected}.values())
    if not collected:
        return 0
    await _fill_buyers_from_shipments(collected)
    async with SessionLocal.begin() as session:
        return (await import_shipped_orders(
            session, collected, captured_at=captured, offline_shop_ids=shops,
        ))["changed"]


async def _fetch_missing_orders(shops: set[str]) -> int:
    """Recover delayed orders and verify the source relationships of split shipments."""
    from app.modules.order.jst_order_read import service_order_filter
    global _missing_order_cursor

    async with SessionLocal() as session:
        parent = aliased(JstOrder)
        sqlite = session.get_bind().dialect.name == "sqlite"

        def has_field(order, key):
            if sqlite:
                return func.json_type(order.payload, f"$.{key}").is_not(None)
            return order.payload.op("->")(key).is_not(None)

        source_parent = original_order_id()
        # Older order snapshots discarded finance labels. Reuse the bounded
        # recovery cursor for monthly orders only, never infer payment from a slip.
        def labels_current(order):
            return or_(has_field(order, "finance_settled"),
                       (func.coalesce(order.q_channel, "") != "业务月结")
                       & ~func.coalesce(JstShipment.labels, "").contains("月结（业务用）"))

        parent_cached = exists(select(parent.order_id).correlate(JstOrder, JstShipment).where(
            parent.order_id == source_parent, has_field(parent, "paid_amount"), labels_current(parent),
        ))
        sibling = aliased(JstShipment)
        has_sibling = exists(select(sibling.id).where(
            sibling.shop_id == JstShipment.shop_id, sibling.so_id == JstShipment.so_id,
            sibling.o_id != JstShipment.o_id, sibling.status == "Confirmed",
        ))
        split_unchecked = JstOrder.payload["split_checked"].as_boolean().is_not(True)
        complete = exists(select(JstOrder.order_id).where(
            JstOrder.order_id == JstShipment.o_id, has_field(JstOrder, "paid_at"),
            or_(~service_order_filter(JstShipment.order_type) &
                ~service_order_filter(JstOrder.q_order_type),
                ((JstOrder.q_service_parent_id != "")
                 & (JstOrder.payload["service_case_id"].as_string() != "")),
                # 无原单的补发可能长期查不到，避免挤占后续补查额度。
                JstOrder.synced_at > datetime.now(UTC) - timedelta(days=1)),
            has_field(JstOrder, "paid_amount"),
            labels_current(JstOrder),
            or_(source_parent.is_(None), parent_cached),
            or_(~split_unchecked, JstShipment.so_id.is_(None), JstShipment.so_id == "",
                (JstOrder.payload["is_split"].as_boolean().is_not(True) & ~has_sibling)),
        ))
        missing = (
            select(JstShipment.o_id, func.min(JstShipment.so_id).label("online_no"))
            .where(*confirmed_outbound_filters(), JstShipment.o_id > _missing_order_cursor,
                   ~complete, JstShipment.o_id.not_in(_cooling_ids()))
            .group_by(JstShipment.o_id).order_by(JstShipment.o_id).limit(_MISSING_ORDER_BATCH)
        )
        batches = (await session.execute(missing)).all()

    if not batches:
        _missing_order_cursor = 0
        return 0

    order_ids = {order_id for order_id, _ in batches}
    async with SessionLocal() as session:
        order_ids.update(await session.scalars(
            select(source_parent).where(JstOrder.order_id.in_(order_ids), source_parent.is_not(None))
        ))
    online_nos = sorted({number for _, number in batches if number})
    records = {}
    captured = datetime.now(UTC)
    if online_nos:
        groups = await _fetch_by_so_ids(online_nos, order_ids)
        records = {int(row["order_id"]): row for row in groups}

    # 仅补线上单号没命中的编号。原单和子单合计最多两批，分页不完整时不记为空。
    remaining = sorted(order_ids - records.keys())
    empty = set()
    for offset in range(0, len(remaining), _MISSING_ORDER_BATCH):
        part = remaining[offset:offset + _MISSING_ORDER_BATCH]
        query = {"o_id": part[0], "page_size": 20} if len(part) == 1 else {"o_ids": part, "page_size": 100}
        try:
            response = await read_page({**query, "page_index": 1})
        except (ValueError, TimeoutError):
            logger.warning("聚水潭内部编号批查失败，保留待查")
            continue
        rows = response["items"]
        found = {int(row["order_id"]): row for row in rows}
        if response["has_next"] is not False or len(found) != len(rows) or not found.keys() <= set(part):
            logger.warning("聚水潭内部编号批查返回不完整或单号不符，保留待查")
            continue
        empty.update(set(part) - found.keys())
        records.update(found)

    changed = 0
    if records:
        async with SessionLocal.begin() as session:
            changed = (await import_shipped_orders(
                session, list(records.values()), captured_at=captured, offline_shop_ids=shops,
            ))["changed"]
    # Bound the SQL exclusion list even if the scheduler is invoked manually.
    for oid in sorted(empty.intersection(row.o_id for row in batches)):
        _remember_miss(oid)
    _missing_order_cursor = batches[-1].o_id if len(batches) == _MISSING_ORDER_BATCH else 0
    logger.info("聚水潭历史订单补查，候选 %d，命中 %d，快照更新 %d",
                len(batches), sum(row.o_id in records for row in batches), changed)
    return changed


_AFTER_SALE_LEASE = 120


def _after_sale_window(cursor, now):
    """只在首次回看七天。中途重启必须保持原查询的起止时间和页码。"""
    watermark = datetime.fromisoformat(cursor.watermark) if cursor.watermark else None
    # now 是整轮订单同步开始的时刻。较早启动的任务可能迟于另一进程进入售后阶段。
    if watermark is not None and watermark >= now:
        return None
    if cursor.page_token:
        start, stop = cursor.page_token.split("|")
        begin, target = datetime.fromisoformat(start), datetime.fromisoformat(stop)
        if target > now:
            return None
    else:
        target = now
        begin = watermark - timedelta(minutes=2) if watermark else now - timedelta(days=7)
    if (begin.tzinfo is None or target.tzinfo is None or begin >= target
            or (watermark is not None and target <= watermark)
            or cursor.page_no < 1 or (not cursor.page_token and cursor.page_no != 1)):
        raise ValueError("售后同步进度异常，未跳过未完成的时间段")
    return begin, target, cursor.page_no


async def _finish_after_sales(session, cursor, *, failed=False):
    cursor.status = "failed" if failed else "idle"
    cursor.lease_expires_at = None
    cursor.last_finished_at = datetime.now(UTC)
    cursor.last_error = "售后同步未完成，已保留进度，下次将自动继续" if failed else None
    if failed or not cursor.page_token:
        await report_sync(session, cursor, "聚水潭售后", business_type="jst_after_sale_sync",
                          failure_content="聚水潭售后连续三次未同步完成，已保留进度，将自动重试。",
                          recovery_content="聚水潭售后已恢复同步，之前中断的批次已完成。")


async def _sync_after_sales(now: datetime, page_limit: int) -> int | None:
    """只在整段完成时返回变更数。读接口时不占用数据库连接。"""
    if page_limit < 1:
        raise ValueError("售后分页上限必须大于零")
    async with SessionLocal() as session:
        cursor = await get_or_create_cursor(session, system_type="JST", shop_id="*", object_type="order_after_sale")
        cursor_id = cursor.id
        window = _after_sale_window(cursor, now)
        if window is None:
            return None
        begin, target, page = window
        cursor.page_token = f"{begin.isoformat()}|{target.isoformat()}"
        try:
            token = await _claim_cursor(session, cursor, now=datetime.now(UTC), lease_seconds=_AFTER_SALE_LEASE)
        except AppError as exc:
            if exc.code == ErrorCode.DUPLICATE:
                return None
            raise

    changed = 0
    try:
        for index in range(page_limit):
            end = min(begin + timedelta(days=1), target)
            captured = datetime.now(UTC)
            response = await read_page({
                "modified_begin": begin.strftime("%Y-%m-%d %H:%M:%S"),
                "modified_end": end.strftime("%Y-%m-%d %H:%M:%S"),
                "page_index": page, "page_size": 100,
            }, after_sales=True)
            # 过滤后可能只剩空页，仍以聚水潭的分页标志为准。
            items, more = response["items"], response["has_next"]
            if not isinstance(items, list) or type(more) is not bool:
                raise ValueError("售后分页结果不完整")
            complete = not more and end == target
            async with SessionLocal.begin() as session:
                cursor = await _lock_owned_cursor(session, cursor_id, token, lease_seconds=_AFTER_SALE_LEASE)
                if items:
                    changed += await import_after_sales(session, items, captured_at=captured)
                    cursor.records_collected += len(items)
                # 售后记录和下一页断点同一事务提交。只在末页推进成功时间。
                if more:
                    page += 1
                else:
                    begin, page = end, 1
                cursor.page_no = page
                cursor.page_token = None if complete else f"{begin.isoformat()}|{target.isoformat()}"
                if complete:
                    cursor.watermark = target.isoformat()
                if complete or index + 1 == page_limit:
                    await _finish_after_sales(session, cursor)
            if complete:
                logger.info("聚水潭售后同步完成，截至 %s，本轮变更 %d", target, changed)
                return changed
    except Exception:
        async with SessionLocal.begin() as session:
            cursor = await _lock_owned_cursor(session, cursor_id, token, lease_seconds=_AFTER_SALE_LEASE)
            await _finish_after_sales(session, cursor, failed=True)
        raise
    logger.info("聚水潭售后同步下轮继续，起点 %s，第 %d 页", begin, page)
    return None


async def sync_recent_orders(*, max_pages: int | None = None) -> dict:
    """Refresh shipped orders and their after-sales data without overlapping refreshes."""
    async with _sync_lock:
        return await _sync_orders(max_pages=max_pages)


async def _sync_orders(*, max_pages: int | None) -> dict:
    global _last_success_at
    now = datetime.now(BUSINESS_TZ)
    begin, end = _sync_window(now)
    shops = {item.strip() for item in settings.jst_order_offline_shop_ids.split(",") if item.strip()}
    page_limit = max_pages or settings.jst_shipment_max_pages
    fetched = changed = 0
    for page in range(1, page_limit + 1):
        captured = datetime.now(UTC)
        result = await read_page({
            "date_type": 0,  # 0 = 按修改时间
            "modified_begin": begin.strftime("%Y-%m-%d %H:%M:%S"),
            "modified_end": end.strftime("%Y-%m-%d %H:%M:%S"),
            "page_index": page, "page_size": 100,
        })
        rows = result["items"]
        fetched += len(rows)
        if rows:
            async with SessionLocal.begin() as session:
                outcome = await import_shipped_orders(session, rows, captured_at=captured, offline_shop_ids=shops)
            changed += outcome["changed"]
        if not result["has_next"]:
            break
    else:
        raise ValueError("聚水潭订单分页超出上限，本轮未跑完")
    _last_success_at = now
    try:
        from .offline_splits import recover
        recovered = await recover(SessionLocal, shops, read_page, _cooling_ids(), _remember_miss)
        if recovered:
            logger.info("近期线下拆单优先补查，快照更新 %d", recovered)
        changed += recovered
    except Exception:
        logger.exception("近期线下拆单原单批查失败，保留原有补查")
    try:
        changed += await _fetch_missing_supply(shops)
    except Exception:
        logger.exception("供销原单批查失败，保留历史补查")
    try:
        changed += await _fetch_missing_web_orders(shops)
    except Exception:
        logger.exception("聚水潭网页订单兜底补查失败")
    try:
        changed += await _fetch_missing_orders(shops)
    except Exception:
        logger.exception("聚水潭已出库订单补查失败")
    try:
        changed += await _fetch_missing_quote_orders(shops)
    except Exception:
        logger.exception("聚水潭报价订单快照补查失败")
    global _quote_cursor
    try:
        from app.modules.order.jst_quotes import match_pending
        async with SessionLocal.begin() as session:
            next_cursor = await match_pending(session, _quote_cursor)
        _quote_cursor = next_cursor
    except Exception:
        logger.exception("聚水潭成交报价关联失败，下轮重试")
    after_sale_changed = None
    try:
        after_sale_changed = await _sync_after_sales(now, page_limit)
    except Exception:
        logger.exception("聚水潭售后同步失败")
    return {
        "fetched": fetched, "changed": changed, "after_sale_changed": after_sale_changed,
        "begin": begin.strftime("%Y-%m-%d %H:%M:%S"), "end": end.strftime("%Y-%m-%d %H:%M:%S"),
    }
