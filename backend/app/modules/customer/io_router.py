"""客户导出接口。"""

from fastapi import APIRouter, Depends, Query, Request, Response
from sqlalchemy import Select, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit import AuditLog, write_audit
from app.core.csvio import csv_bytes
from app.core.database import get_db
from app.core.deps import CurrentUser, client_ip, require_permission
from app.core.errors import AppError, ErrorCode
from app.modules.customer import io as io_util
from app.modules.customer import service as svc
from app.modules.customer.schema import CustomerExportFilter, CustomerExportPurpose
from app.modules.settings import service as settings_service

router = APIRouter(tags=["Customer"])


async def _export(
    user,
    session: AsyncSession,
    stmt: Select | None = None,
    request: Request | None = None,
    *,
    purpose: CustomerExportPurpose,
    purpose_note: str | None = None,
    filters: dict | None = None,
) -> Response:
    """共用导出实现：查行 → 补负责人名 → 生成 CSV。

    数据范围由调用方加进 `stmt`（两个入口都加了，不能漏）。
    导出闸门（§11.2/场景19）：独立权限在路由层把住；这里做规模阈值
    和导出审计——"能看列表"不再等于"能批量拿走本范围全部客户"。
    """
    if stmt is None:
        stmt = await svc.apply_data_scope(
            svc.not_deleted(svc.build_list_stmt()), user, session
        )
    rows = (await session.execute(stmt)).scalars().all()

    export_limit = int(await settings_service.get_number(session, "export", "limit", 5000))
    if len(rows) > export_limit:
        raise AppError(
            ErrorCode.PARAM_ERROR,
            f"本次导出 {len(rows)} 条，超过单次上限 {export_limit}。"
            "请缩小筛选范围，或联系管理员调整 export.limit 配置",
            413,
        )
    await write_audit(
        session,
        operator_id=user.id,
        action="export",
        business_type="customer",
        after={
            "purpose": purpose.value,
            "purpose_note": purpose_note,
            "count": len(rows),
            "data_scope": user.data_scope,
            "filters": filters or {},
            "customer_ids": [row.id for row in rows[:200]],
            "customer_ids_truncated": len(rows) > 200,
        },
        ip=client_ip(request) if request else None,
    )
    await _alert_if_abnormal(session, user=user, ip=client_ip(request) if request else None)
    await session.commit()
    from app.modules.customer.followers import followers_map

    follower_map = await followers_map(session, [row.id for row in rows])

    content = csv_bytes(
        [
            io_util.customer_export_row(
                row,
                "、".join(item["name"] for item in follower_map.get(row.id, [])),
            )
            for row in rows
        ],
        io_util.EXPORT_HEADERS,
    )
    return Response(
        content=content,
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": "attachment; filename*=UTF-8''customers.csv"},
    )


async def _alert_if_abnormal(session: AsyncSession, *, user, ip: str | None) -> None:
    """异常批量访问告警（文档 §六）：同一人在窗口期内累计导出条数超阈值 → 推管理员。

    只在导出动作之后检查，命中写一条 export_alert 审计并站内推给管理员；
    不阻断业务（该拦的大单条导出已被 export.limit 拦）。阈值与窗口可配。
    """
    from datetime import UTC, datetime, timedelta

    from app.modules.notification import service as notification_service

    alert_rows = int(await settings_service.get_number(session, "export", "alert_rows", 20000))
    window_hours = int(
        await settings_service.get_number(session, "export", "alert_window_hours", 24)
    )
    since = datetime.now(UTC) - timedelta(hours=window_hours)
    # 导出条数存在审计的 after_data['count'] 里（JSONB），窗口内条数很少，直接取回再累加
    payloads = (
        await session.execute(
            select(AuditLog.after_data).where(
                AuditLog.operator_id == user.id,
                AuditLog.action == "export",
                AuditLog.business_type == "customer",
                AuditLog.created_at >= since,
            )
        )
    ).scalars().all()
    total = sum(int((payload or {}).get("count") or 0) for payload in payloads)
    if total > alert_rows:
        await write_audit(
            session,
            operator_id=user.id,
            action="export_alert",
            business_type="customer",
            after={
                "window_hours": window_hours,
                "rows_in_window": total,
                "threshold": alert_rows,
            },
            ip=ip,
        )
        try:
            await notification_service.notify_roles(
                session,
                role_codes=["admin"],
                type_="system",
                title="异常批量导出提醒",
                content=(
                    f"{getattr(user, 'name', '某用户')} 在 {window_hours} 小时内累计导出客户 "
                    f"{total} 条，超过阈值 {alert_rows}，请核实用途"
                ),
                business_type="customer",
                business_id=None,
                exclude_user_id=user.id,
            )
        except Exception:  # noqa: BLE001 —— 告警失败不能挡住导出本身
            pass


@router.get("/customers/export")
async def export_customers(
    request: Request,
    purpose: CustomerExportPurpose,
    purpose_note: str | None = Query(default=None, max_length=200),
    # 导出闸门（§11.2/场景19）：批量导出是独立授权，与 customer:view 分开——
    # "能看列表"不再等于"能批量拿走本范围全部客户"。admin 角色默认放行
    user: CurrentUser = Depends(require_permission("customer:export")),
    session: AsyncSession = Depends(get_db),
):
    """导出当前用户数据范围内的全部客户。"""
    if purpose == CustomerExportPurpose.OTHER and not (purpose_note or "").strip():
        raise AppError(ErrorCode.PARAM_ERROR, "用途选择“其他”时，补充说明必填", 422)
    if purpose != CustomerExportPurpose.OTHER and (purpose_note or "").strip():
        raise AppError(ErrorCode.PARAM_ERROR, "仅用途选择“其他”时填写补充说明", 422)
    return await _export(
        user, session, request=request, purpose=purpose,
        purpose_note=(purpose_note or "").strip() or None,
    )


@router.post("/customers/export")
async def export_customers_filtered(
    payload: CustomerExportFilter,
    request: Request,
    user: CurrentUser = Depends(require_permission("customer:export")),
    session: AsyncSession = Depends(get_db),
):
    """按筛选条件导出客户（03-API §7 `POST /customers/export`）。

    筛选条件放 body，参数与列表页一致 —— "列表页筛出什么就导出什么"。
    数据范围仍然强制生效。
    """
    stmt = await svc.filtered_customers(
        session, user, keyword=payload.keyword, level=payload.level, status=payload.status,
        source=payload.source, owner_id=payload.owner_id, mine=payload.mine,
        is_distributor=payload.is_distributor, pool_status=payload.pool_status, activity=payload.activity, stage=payload.stage,
    )
    filters = {
        "keyword_applied": bool(payload.keyword and payload.keyword.strip()),
        "level": payload.level,
        "stage": payload.stage,
        "activity": payload.activity,
        "status": payload.status,
        "source": payload.source,
        "owner_id": payload.owner_id,
        "pool_status": payload.pool_status,
        "customer_group": None if payload.is_distributor is None else ("distribution" if payload.is_distributor else "ordinary"),
    }
    filters = {key: value for key, value in filters.items() if value is not None and value is not False}
    return await _export(
        user,
        session,
        stmt=stmt,
        request=request,
        purpose=payload.purpose,
        purpose_note=payload.purpose_note,
        filters=filters,
    )
