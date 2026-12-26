"""正式对客动作：调用方先锁报价及版本，事实、留痕和通知待办同事务提交。"""

from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit import AuditLog, write_audit
from app.core.errors import AppError, ErrorCode
from app.modules.followup.service import record_and_notify
from app.modules.notification.model import BusinessEvent
from app.modules.quote.model import Quote, QuoteSendLog, QuoteVersion
from app.modules.quote.schema import SendRequest
from app.modules.quote.service import (
    ensure_items_cost_complete,
    ensure_freight_confirmed,
    ensure_items_master_confirmed,
    ensure_no_live_jst_submission,
    quote_is_expired,
    version_items,
)


def ensure_current_version(quote: Quote, version: QuoteVersion) -> None:
    if quote.current_version_id != version.id:
        raise AppError(ErrorCode.STATUS_NOT_ALLOWED, "该版本已不是当前版本，请切换到当前版本操作", 422)


def ensure_customer_response_allowed(quote: Quote, version: QuoteVersion) -> None:
    ensure_current_version(quote, version)
    if (quote.status != "sent" or version.sent_at is None
            or version.approval_status != "approved"
            or version.accepted_at is not None or version.declined_at is not None):
        raise AppError(ErrorCode.STATUS_NOT_ALLOWED, "只有正式发送且未处理客户结果的当前版本才能接受或拒绝", 422)


async def _record(session, quote, version, operator_id, *, action, label, content, ip, after):
    await write_audit(session, operator_id=operator_id, action=action,
                      business_type="quote", business_id=quote.id,
                      after={"version_id": version.id, "version_no": version.version_no, **after}, ip=ip)
    await record_and_notify(
        session, customer_id=quote.customer_id, owner_id=quote.owner_id,
        operator_id=operator_id, exclude_user_id=operator_id,
        title=f"{label} {quote.quote_no} V{version.version_no}",
        content=content, business_type="quote", business_id=quote.id,
        quote_id=quote.id, opportunity_id=quote.opportunity_id,
        event_key=after.get("event_key") or f"quote:{action}:{version.id}",
    )


async def ensure_version_sendable(session: AsyncSession, *, quote: Quote, version: QuoteVersion) -> None:
    """正式发送与 AI 只读检查共用，不登记发送事实。"""
    ensure_current_version(quote, version)
    if version.approval_status != "approved":
        raise AppError(ErrorCode.APPROVAL_PENDING, "报价未通过审批，不能发送", 422)
    if (quote.status not in ("approved", "sent") or version.accepted_at is not None
            or version.declined_at is not None):
        raise AppError(ErrorCode.STATUS_NOT_ALLOWED, "当前报价状态不能标记发送，请新建版本后重新审批", 422)
    if quote_is_expired(quote.valid_until):
        raise AppError(ErrorCode.STATUS_NOT_ALLOWED, "报价已过有效期，请新建版本并更新有效期后发送", 422)
    await ensure_items_cost_complete(session, version_id=version.id)
    await ensure_items_master_confirmed(session, version_id=version.id)
    await ensure_freight_confirmed(session, version_id=version.id)


async def mark_version_sent(
    session: AsyncSession, *, quote: Quote, version: QuoteVersion,
    operator_id: int, payload: SendRequest, ip: str | None = None,
) -> bool:
    """第一次确认无 key 也安全重试；显式新 key 表示同版本再次实际发送。"""
    event_key = f"quote:send:{version.id}:{payload.request_key or 'initial'}"
    if (await session.execute(select(BusinessEvent.id).where(
            BusinessEvent.event_key == event_key))).scalar_one_or_none() is not None:
        previous = (await session.execute(select(AuditLog.after_data).where(
            AuditLog.business_type == "quote", AuditLog.business_id == quote.id,
            AuditLog.action == "send", AuditLog.after_data["event_key"].as_string() == event_key,
        ).limit(1))).scalar_one_or_none()
        if previous and (previous.get("channel") != payload.channel
                         or previous.get("receiver") != payload.receiver):
            raise AppError(ErrorCode.PARAM_ERROR, "该请求编号已用于另一条发送记录，请为实际再次发送使用新的编号", 422)
        return False
    # 兼容旧发送事实，不因接口重试补造一次发送或重置计时。
    if version.sent_at is not None and payload.request_key is None:
        return False
    await ensure_no_live_jst_submission(session, quote.id)
    await ensure_version_sendable(session, quote=quote, version=version)
    now = datetime.now(UTC)
    if version.sent_at is None:
        # 空串表示本次明确留空，历史已发送的 NULL 仍表示没有快照。
        for item in await version_items(session, version.id):
            if item.sku_id is not None and item.unit_snapshot is None:
                item.unit_snapshot = ""
    version.sent_at = now
    quote.status = "sent"
    log = QuoteSendLog(quote_version_id=version.id, channel=payload.channel,
                       receiver=payload.receiver, sent_by=operator_id, status="success", sent_at=now)
    session.add(log)
    await session.flush()
    content = (f"{quote.quote_no} V{version.version_no} 已正式发送，"
               f"渠道：{payload.channel}；收件人：{payload.receiver or '未登记'}")
    await _record(session, quote, version, operator_id, action="send", label="报价已正式发送",
                  content=content, ip=ip,
                  after={"channel": payload.channel, "receiver": payload.receiver,
                         "send_log_id": log.id, "event_key": event_key})
    await advance_quoted_stage(session, quote=quote, version=version,
                               operator_id=operator_id, ip=ip)
    return True


async def advance_quoted_stage(session: AsyncSession, *, quote: Quote, version: QuoteVersion,
                               operator_id: int, ip: str | None = None) -> bool:
    """历史商机关联仅保留供追溯，不再自动推进商机。"""
    return False


async def accept_version(
    session: AsyncSession, *, quote: Quote, version: QuoteVersion,
    operator_id: int, ip: str | None = None,
) -> bool:
    if version.accepted_at is not None:
        return False
    ensure_customer_response_allowed(quote, version)
    if quote_is_expired(quote.valid_until):
        raise AppError(ErrorCode.STATUS_NOT_ALLOWED,
                       f"报价已过有效期（{quote.valid_until}），请新建版本并更新有效期后接受", 422)
    await ensure_no_live_jst_submission(session, quote.id)
    version.accepted_at = datetime.now(UTC)
    quote.status = "accepted"
    await _record(session, quote, version, operator_id, action="accept", label="客户已接受报价",
                  content=f"{quote.quote_no} V{version.version_no} 客户已接受", ip=ip,
                  # B02-15：接受时的总金额一起留痕，事后能复算"接受的是多少钱那一版"
                  after={"total_amount": version.total_amount})
    return True


async def decline_version(
    session: AsyncSession, *, quote: Quote, version: QuoteVersion,
    operator_id: int, reason: str | None, ip: str | None = None,
) -> bool:
    if version.declined_at is not None:
        return False
    ensure_customer_response_allowed(quote, version)
    await ensure_no_live_jst_submission(session, quote.id)
    version.declined_at = datetime.now(UTC)
    quote.status = "declined"
    quote.archived = True
    quote.archive_reason = (reason or "").strip() or "客户已拒绝"
    await _record(session, quote, version, operator_id, action="decline", label="客户已拒绝报价",
                  content=f"{quote.quote_no} V{version.version_no} 客户已拒绝；原因：{reason or '未填写'}",
                  ip=ip, after={"reason": reason, "total_amount": version.total_amount})
    return True
