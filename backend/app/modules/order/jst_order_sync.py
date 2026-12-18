"""聚水潭订单状态增量同步（订单中心尽量实时）。

订单表 jst_orders 原先只有一次性快照：聚水潭那边的状态变了（问题单转已发货、
取消、付款变化），CRM 一直挂着旧状态。这里按「修改时间」窗口把最近改过的单
拉回来 upsert：

- 定时任务每 N 分钟跑一次（jst_order_sync_minutes）；
- 打开订单中心列表时顺手触发一次（maybe_refresh_in_background），不阻塞响应。

窗口默认回看 60 分钟，避免进程重启造成的空档；聚水潭单次时间窗上限 7 天。
"""
import asyncio
from datetime import UTC, datetime, timedelta
import logging

from sqlalchemy import exists, func, or_, select
from sqlalchemy.orm import aliased

from app.core.config import settings
from app.core.database import SessionLocal
from app.core.timebase import BUSINESS_TZ
from app.modules.order.jst_after_sales import import_after_sales
from app.modules.order.jst_order_read import with_original_orders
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
_sync_lock = asyncio.Lock()

#: 打开页面触发的后台刷新任务（同一时刻只允许一个）
_background_task: asyncio.Task | None = None
_background_started_at: datetime | None = None


def _sync_window(now: datetime) -> tuple[datetime, datetime]:
    """本次同步的时间窗（北京时间，聚水潭接口只认本地时间字符串）。"""
    begin = now - timedelta(minutes=settings.jst_order_sync_lookback_minutes)
    if _last_success_at is not None:
        # 多留 2 分钟重叠，防止两次窗口边界上的单被漏掉
        begin = min(begin, _last_success_at - timedelta(minutes=2))
    earliest = now - timedelta(days=7)  # 聚水潭接口单次时间窗上限
    return max(begin, earliest), now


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
                has_field(JstOrder, "service_parent_id")),
            has_field(JstOrder, "paid_amount"),
            labels_current(JstOrder),
            or_(source_parent.is_(None), parent_cached),
            or_(~split_unchecked, JstShipment.so_id.is_(None), JstShipment.so_id == "",
                (JstOrder.payload["is_split"].as_boolean().is_not(True) & ~has_sibling)),
        ))
        missing = (
            select(JstShipment.o_id, func.min(JstShipment.so_id).label("online_no"))
            .where(*confirmed_outbound_filters(), JstShipment.o_id > _missing_order_cursor,
                   ~complete)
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
            response = await read_page({"so_ids": online_nos, "page_index": page, "page_size": 100})
            group.extend(row for row in response["items"] if row.get("online_order_no") in online_nos
                         or int(row["order_id"]) in order_ids)
            if not response["has_next"]:
                group = with_original_orders(group)
                break
        # Include sibling and parent metadata from the verified response. import_shipped_orders
        # still admits only shipped orders and the proven originals of shipped children.
        records = {int(row["order_id"]): row for row in group}

    # A split order may not be in the first response for a shared online number.
    for order_id in sorted(order_ids - records.keys()):
        try:
            response = await read_page({"o_id": order_id, "page_index": 1, "page_size": 20})
        except (ValueError, TimeoutError):
            logger.warning("聚水潭单号补查暂未成功，稍后重试：%s", order_id)
            continue
        records.update((order_id, row) for row in response["items"] if int(row["order_id"]) == order_id)

    changed = 0
    if records:
        async with SessionLocal.begin() as session:
            changed = (await import_shipped_orders(
                session, list(records.values()), captured_at=captured, offline_shop_ids=shops,
            ))["changed"]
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
        changed += await _fetch_missing_orders(shops)
    except Exception:
        logger.exception("聚水潭已出库订单补查失败")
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


def maybe_refresh_in_background(min_interval_seconds: int = 60) -> None:
    """打开订单中心时顺手补一次状态。异步执行，不拖慢列表响应。"""
    global _background_task, _background_started_at
    if not settings.jst_order_sync_enabled:
        return
    now = datetime.now(UTC)
    if _background_task is not None and not _background_task.done():
        return
    if (_background_started_at is not None
            and (now - _background_started_at).total_seconds() < min_interval_seconds):
        return
    _background_started_at = now
    _background_task = asyncio.create_task(_run_background())


async def _run_background() -> None:
    try:
        result = await sync_recent_orders()
        if result["fetched"]:
            logger.info("订单中心打开刷新：拉取 %s 单，更新 %s 单", result["fetched"], result["changed"])
    except Exception:
        logger.exception("订单中心打开刷新失败")
