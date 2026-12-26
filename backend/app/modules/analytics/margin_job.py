"""客户贡献与毛利增量核算。计算失败后独立记录状态和技术提醒。"""
import logging
from datetime import UTC, datetime

from app.core.database import SessionLocal

log = logging.getLogger("crm.scheduler")


async def run(*, sessions=SessionLocal) -> None:
    started = datetime.now(UTC)
    try:
        from .margin_store import refresh
        count = await refresh()
        if count is None:  # 另一实例正在核算，不改变连续失败次数或恢复状态。
            return
    except Exception:
        log.exception("客户贡献与毛利核算失败，下次调度重试")
        failed = True
    else:
        failed = False
        if count:
            log.info("客户贡献与毛利已更新 %d 条", count)

    from app.modules.erp.collection import get_or_create_cursor
    from app.modules.product.sync_alerts import report_sync

    async with sessions() as session:
        cursor = await get_or_create_cursor(
            session, system_type="CRM", shop_id="*", object_type="customer_margin",
        )
        cursor.last_started_at = started
        cursor.last_finished_at = datetime.now(UTC)
        cursor.status = "failed" if failed else "idle"
        cursor.last_error = "客户贡献与毛利核算失败，将自动重试" if failed else None
        await report_sync(
            session, cursor, "客户贡献与毛利", business_type="customer_margin_sync",
            failure_content="客户贡献与毛利已连续三次更新失败。系统将自动重试，恢复后会再次通知。",
            recovery_content="客户贡献与毛利已恢复更新。",
        )
        await session.commit()
