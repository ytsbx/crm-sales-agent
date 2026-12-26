"""按已持锁的采集任务统计整轮失败，分页及请求重试不单独计数。"""
import logging

from sqlalchemy import select

from app.modules.notification.model import Notification
from app.modules.notification.service import TECH_ACCOUNT, notify_roles


async def report_sync(session, cursor, label: str, *, business_type: str = "jst_product_sync",
                      failure_content: str | None = None, recovery_content: str | None = None) -> None:
    failed = cursor.status == "failed"
    previous_count = cursor.retry_count or 0
    cursor.retry_count = previous_count + 1 if failed else 0
    if max(previous_count, cursor.retry_count) < 3:
        return
    failure_title = f"{label}同步连续失败"
    try:
        async with session.begin_nested():
            previous = await session.scalar(select(Notification.title).where(
                Notification.user_id == TECH_ACCOUNT[0],
                Notification.type == "system_alert",
                Notification.business_type == business_type,
                Notification.business_id == cursor.id,
            ).order_by(Notification.id.desc()).limit(1))
            if failed == (previous == failure_title):
                return
            if failed:
                content = failure_content or (
                    f"已连续 {cursor.retry_count} 轮未完成，数据可能延迟。系统将自动重试，请检查聚水潭同步日志。"
                )
            else:
                content = recovery_content or "本轮同步已完成，请以最新同步数据为准。"
            await notify_roles(
                session, role_codes=["admin"], type_="system_alert",
                business_type=business_type, business_id=cursor.id,
                title=failure_title if failed else f"{label}同步已恢复",
                content=content,
            )
    except Exception:
        logging.getLogger(__name__).exception("同步通知记录失败，任务编号 %s", cursor.id)
