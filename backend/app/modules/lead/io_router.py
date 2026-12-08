"""线索 CSV 导出与软删/恢复（对齐 03-API §6）。

单独成 router 的原因和客户一样：`/leads/export` 这类静态路径必须注册在
`/leads/{lead_id}` 之前，否则会被动态路由抢先匹配
（`/leads/export` 会被当成 lead_id="export" 解析失败）。
"""

from datetime import UTC, datetime

from fastapi import APIRouter, Depends, Request, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit import write_audit
from app.core.csvio import csv_bytes
from app.core.database import get_db
from app.core.deps import CurrentUser, client_ip, require_permission
from app.core.errors import AppError, ErrorCode
from app.core.response import ok
from app.modules.lead import io as io_util
from app.modules.lead import service as svc
from app.modules.lead.model import Lead
from app.modules.lead.schema import LeadExportFilter

router = APIRouter(tags=["Lead"])


async def _follower_names(session: AsyncSession, lead_rows: list[Lead]) -> dict[int, str]:
    from app.modules.lead.followers import followers_map

    mapping = await followers_map(session, [row.id for row in lead_rows])
    return {
        lead_id: "、".join(item["name"] for item in items)
        for lead_id, items in mapping.items()
    }


async def _export(user, session: AsyncSession, stmt) -> Response:
    rows = (await session.execute(stmt)).scalars().all()
    follower_names = await _follower_names(session, rows)
    content = csv_bytes(
        [
            io_util.lead_export_row(row, follower_names.get(row.id))
            for row in rows
        ],
        io_util.EXPORT_HEADERS,
    )
    return Response(
        content=content,
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": "attachment; filename*=UTF-8''leads.csv"},
    )


@router.get("/leads/export")
async def export_leads(
    include_deleted: bool = False,
    user: CurrentUser = Depends(require_permission("lead:view")),
    session: AsyncSession = Depends(get_db),
):
    """导出当前用户数据范围内的线索。`include_deleted=true` 带上回收站的。"""
    stmt = await svc.apply_data_scope(
        svc.build_lead_stmt(include_deleted=include_deleted), user, session
    )
    return await _export(user, session, stmt)


@router.post("/leads/export")
async def export_leads_filtered(
    payload: LeadExportFilter,
    user: CurrentUser = Depends(require_permission("lead:view")),
    session: AsyncSession = Depends(get_db),
):
    """按筛选条件导出线索（03-API §6）。

    参数与列表页一致 —— "列表页筛出什么就导出什么"。
    """
    stmt = await svc.apply_data_scope(
        svc.build_lead_stmt(
            keyword=payload.keyword,
            status=payload.status,
            source=payload.source,
            owner_id=payload.owner_id,
            region=payload.region,
            include_deleted=payload.include_deleted,
        ),
        user,
        session,
    )
    return await _export(user, session, stmt)


@router.delete("/leads/{lead_id}")
async def delete_lead(
    lead_id: int,
    request: Request,
    user: CurrentUser = Depends(require_permission("lead:assign")),
    session: AsyncSession = Depends(get_db),
):
    """软删线索（进回收站）。

    已经转化过的线索不给删 —— 转化的客户/联系人/商机指着它，
    删掉会让"这条客户从哪来的"断线。要清理就走废弃（discard）。
    """
    lead = await svc.get_visible_lead(session, user, lead_id)
    if lead.converted_customer_id is not None or lead.status == "converted":
        raise AppError(
            ErrorCode.STATUS_NOT_ALLOWED,
            "该线索已转化，不能删除；如需终止请使用废弃",
        )
    lead.deleted_at = datetime.now(UTC)
    await session.flush()
    await write_audit(
        session,
        operator_id=user.id,
        action="delete",
        business_type="lead",
        business_id=lead.id,
        before=svc.serialize_lead(lead),
        ip=client_ip(request),
    )
    await session.commit()
    return ok(None, "线索已删除，可在回收站恢复")


@router.post("/leads/{lead_id}/restore")
async def restore_lead(
    lead_id: int,
    request: Request,
    user: CurrentUser = Depends(require_permission("lead:assign")),
    session: AsyncSession = Depends(get_db),
):
    """从回收站恢复线索。"""
    lead = await svc.lock_lead(session, user, lead_id, include_deleted=True)
    if lead.deleted_at is None:
        raise AppError(ErrorCode.STATUS_NOT_ALLOWED, "该线索没有被删除，无需恢复")
    before = svc.serialize_lead(lead)
    if lead.status == "invalid":
        from app.modules.lead.followers import has_active_followers

        lead.status = (
            "following" if await has_active_followers(session, lead.id) else "pending"
        )
        lead.invalid_reason = None
    lead.deleted_at = None
    await session.flush()
    await write_audit(
        session,
        operator_id=user.id,
        action="restore",
        business_type="lead",
        business_id=lead.id,
        before=before,
        after=svc.serialize_lead(lead),
        ip=client_ip(request),
    )
    await session.commit()
    return ok(svc.serialize_lead(lead), "线索已恢复")
