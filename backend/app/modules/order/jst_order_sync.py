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
from app.core.timebase import BUSINESS_TZ
from app.modules.order.jst_after_sales import import_after_sales
from app.modules.order.jst_order_read import ORDER_WEB_BROWSER_MAX_IDS, with_original_orders
from app.modules.order.jst_order_store import (
    JstOrder, confirmed_outbound_filters, import_shipped_orders, original_order_id, read_page,
)
from app.modules.shipment.model import JstShipment

logger = logging.getLogger(__name__)

#: 进程内记住上次成功同步的时刻：重启后第一轮把中间的空档一起补上
_last_success_at: datetime | None = None
_last_after_sale_success_at: datetime | None = None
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


_SUPPLY_SO_CHUNK = 100
_SUPPLY_SO_MAX_PAGES = 5


def _usable_supply_rows(records: list[dict]) -> list[dict]:
    """只接收正式接口/网页返回的供销Plus人民币行，不完整或外币留待后续重试/拒绝。"""
    return [r for r in records if "供销Plus" in (r.get("order_type") or "")
            and not r.get("unsupported_currency") and r.get("currency") in (None, "", "RMB", "CNY")]


async def _fetch_supply_by_so_ids(online_nos: list[str], target_ids: set[int]) -> list[dict]:
    """按线上单号批量走正式订单接口；只有完整分页才建立拆单父子关系。"""
    numbers = sorted({str(value).strip() for value in online_nos if str(value or "").strip()})
    records = {}
    for offset in range(0, len(numbers), _SUPPLY_SO_CHUNK):
        chunk = numbers[offset:offset + _SUPPLY_SO_CHUNK]
        chunk_set = set(chunk)
        group = []
        complete = False
        for page in range(1, _SUPPLY_SO_MAX_PAGES + 1):
            try:
                response = await read_page({"so_ids": chunk, "page_index": page, "page_size": 100})
            except (ValueError, TimeoutError):
                logger.warning("供销线上单号批量查询失败，转内部编号或网页补查", exc_info=True)
                break
            group.extend(row for row in response["items"]
                         if str(row.get("online_order_no") or "").strip() in chunk_set
                         or int(row["order_id"]) in target_ids)
            if not response["has_next"]:
                group = with_original_orders(group)
                complete = True
                break
        if not complete:
            logger.warning("供销线上单号批量查询未完整返回，留待后续补查")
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
                await _fetch_supply_by_so_ids(online_nos, set(ids))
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
                # 无原单的补发可能长期查不到，避免挤占每轮 20 张的额度。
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
            .group_by(JstShipment.o_id).order_by(JstShipment.o_id).limit(20)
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
        group = []
        for page in range(1, 6):
            try:
                response = await read_page({"so_ids": online_nos, "page_index": page, "page_size": 100})
            except (ValueError, TimeoutError):
                logger.warning("线上单号查询失败，改按内部编号复核")
                group = []
                break
            group.extend(row for row in response["items"] if row.get("online_order_no") in online_nos
                         or int(row["order_id"]) in order_ids)
            if not response["has_next"]:
                group = with_original_orders(group)
                break
        # Include sibling and parent metadata from the verified response. import_shipped_orders
        # still admits only shipped orders and the proven originals of shipped children.
        records = {int(row["order_id"]): row for row in group}

    # A split order may not be in the first response for a shared online number.
    empty = set()
    failures = 0
    for order_id in sorted(order_ids - records.keys()):
        try:
            response = await read_page({"o_id": order_id, "page_index": 1, "page_size": 20})
        except (ValueError, TimeoutError):
            logger.warning("聚水潭单号补查暂未成功，稍后重试：%s", order_id)
            failures += 1
            if failures >= 2:
                break
            continue
        if not response["items"] and not response["has_next"]:
            empty.add(order_id)
        records.update((order_id, row) for row in response["items"] if int(row["order_id"]) == order_id)

    changed = 0
    if records:
        async with SessionLocal.begin() as session:
            changed = (await import_shipped_orders(
                session, list(records.values()), captured_at=captured, offline_shop_ids=shops,
            ))["changed"]
    # Bound the SQL exclusion list even if the scheduler is invoked manually.
    for oid in sorted(empty.intersection(row.o_id for row in batches)):
        _remember_miss(oid)
    _missing_order_cursor = batches[-1].o_id if len(batches) == 20 else 0
    return changed


# Protected by _sync_lock. A restart intentionally replays the seven-day window.
_after_sale_cursor: tuple[datetime, datetime, int] | None = None


async def _sync_after_sales(now: datetime, page_limit: int) -> int:
    global _last_after_sale_success_at, _after_sale_cursor
    if _after_sale_cursor is None:
        begin = now - timedelta(days=7)
        if _last_after_sale_success_at:
            begin = max(begin, _last_after_sale_success_at - timedelta(minutes=2))
        _after_sale_cursor = (begin, now, 1)
    changed = 0
    for _ in range(page_limit):
        begin, target, page = _after_sale_cursor
        end = min(begin + timedelta(days=1), target)
        captured = datetime.now(UTC)
        response = await read_page({
            "modified_begin": begin.strftime("%Y-%m-%d %H:%M:%S"),
            "modified_end": end.strftime("%Y-%m-%d %H:%M:%S"),
            "page_index": page, "page_size": 100,
        }, after_sales=True)
        if response["items"]:
            async with SessionLocal.begin() as session:
                changed += await import_after_sales(session, response["items"], captured_at=captured)
        # Advance only after commit. Filtered pages may be empty despite has_next.
        if response["has_next"]:
            _after_sale_cursor = (begin, target, page + 1)
        elif end < target:
            _after_sale_cursor = (end, target, 1)
        else:
            _last_after_sale_success_at = target
            _after_sale_cursor = None
            logger.info("聚水潭售后同步完成，截至 %s，本轮变更 %d", target, changed)
            return changed
    logger.info("聚水潭售后同步下轮继续，起点 %s，第 %d 页", _after_sale_cursor[0], _after_sale_cursor[2])
    return changed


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
        changed += await _fetch_missing_supply(shops)
    except Exception:
        logger.exception("供销原单批查失败，保留原有逐笔补查")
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
        if _after_sale_cursor is not None:
            after_sale_changed = None
    except Exception:
        logger.exception("聚水潭售后同步失败")
    return {
        "fetched": fetched, "changed": changed, "after_sale_changed": after_sale_changed,
        "begin": begin.strftime("%Y-%m-%d %H:%M:%S"), "end": end.strftime("%Y-%m-%d %H:%M:%S"),
    }
