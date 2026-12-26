"""按分钟刷新客户产品销售。刷新事务和告警记录独立提交。"""
import logging
from datetime import UTC, datetime

from app.core.database import SessionLocal

log = logging.getLogger("crm.scheduler")


async def run(*, sessions=SessionLocal) -> None:
    started = datetime.now(UTC)
    try:
        from .customer_sales_store import refresh
        count = await refresh()
        if count is None:  # 另一实例持锁，既不增加失败次数，也不解除故障。
            return
    except Exception:
        log.exception("客户销售汇总更新失败，下次调度重试")
        failed = True
    else:
        failed = False
        if count:
            log.info("客户销售汇总已更新 %d 条", count)

    from app.modules.erp.collection import get_or_create_cursor
    from app.modules.product.sync_alerts import report_sync

    async with sessions() as session:
        cursor = await get_or_create_cursor(
            session, system_type="CRM", shop_id="*", object_type="customer_sales",
        )
        cursor.last_started_at = started
        cursor.last_finished_at = datetime.now(UTC)
        cursor.status = "failed" if failed else "idle"
        cursor.last_error = "客户销售汇总更新失败，将自动重试" if failed else None
        await report_sync(
            session, cursor, "客户销售汇总", business_type="customer_sales_sync",
            failure_content="客户档案的销售数据可能延迟，系统将自动重试，恢复后会再次通知。",
            recovery_content="客户档案的销售数据已恢复更新。",
        )
        await session.commit()
