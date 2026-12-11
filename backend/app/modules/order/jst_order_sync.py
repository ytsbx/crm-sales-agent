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

from app.core.config import settings
from app.core.database import SessionLocal
from app.core.timebase import BUSINESS_TZ
from app.modules.order.jst_order_store import import_orders, read_page

logger = logging.getLogger(__name__)

#: 进程内记住上次成功同步的时刻：重启后第一轮把中间的空档一起补上
_last_success_at: datetime | None = None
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


async def sync_recent_orders(*, max_pages: int | None = None) -> dict:
    """拉最近改动的订单并 upsert。返回拉取/入库统计。"""
    global _last_success_at
    now = datetime.now(BUSINESS_TZ)
    begin, end = _sync_window(now)
    shops = {item.strip() for item in settings.jst_order_offline_shop_ids.split(",") if item.strip()}
    page_limit = max_pages or settings.jst_shipment_max_pages
    fetched = changed = 0
    for page in range(1, page_limit + 1):
        result = await read_page({
            "date_type": 0,  # 0 = 按修改时间
            "modified_begin": begin.strftime("%Y-%m-%d %H:%M:%S"),
            "modified_end": end.strftime("%Y-%m-%d %H:%M:%S"),
            "page_index": page, "page_size": 100,
        })
        rows = result["items"]
        fetched += len(rows)
        if rows:
            captured = datetime.now(UTC)
            async with SessionLocal.begin() as session:
                outcome = await import_orders(session, rows, captured_at=captured, offline_shop_ids=shops)
            changed += outcome["changed"]
        if not result["has_next"]:
            break
    else:
        raise ValueError("聚水潭订单分页超出上限，本轮未跑完")
    _last_success_at = now
    return {
        "fetched": fetched, "changed": changed,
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
