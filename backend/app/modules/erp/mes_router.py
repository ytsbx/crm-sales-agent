"""独立 MES 联调接口（不进现有聚水潭 ERP 流程）。

本地联调时把 MES_BASE_URL/KEY/SECRET 指向本机模拟 MES 或测试 MES 即可；
生产部署时只改配置，不改这套接口路径。

  GET  /integrations/mes/readiness
  GET  /integrations/mes/queue
  GET  /integrations/mes/queue/{jst_order_id}
  PUT  /integrations/mes/queue/{jst_order_id}
  POST /integrations/mes/queue/{jst_order_id}/submit
  POST /integrations/mes/queue/{jst_order_id}/approve
  POST /integrations/mes/queue/{jst_order_id}/reject
  POST /integrations/mes/orders/{jst_order_id}/push
  GET  /integrations/mes/orders/{jst_order_id}/status
  POST /integrations/mes/orders/{jst_order_id}/query
  GET  /integrations/mes/materials
"""

from datetime import date
from typing import Any

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, ConfigDict
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit import write_audit
from app.core.database import get_db
from app.core.deps import CurrentUser, client_ip, require_permission
from app.core.errors import AppError, ErrorCode
from app.core.response import ok
from app.modules.erp import mes_service
from app.modules.erp.mes_adapter import MesError
from app.modules.erp.mes_model import PLAN_APPROVED, PLAN_NOT_REQUIRED
from app.modules.erp.schema import MesPlanSaveRequest, MesRejectRequest
from app.modules.quote.jst_order_submit import receipt_for_order

router = APIRouter(tags=["MES"])


class MesPushRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    #: 旧入口兼容字段。新流程的交期在待确认份额里填写并随审批冻结，
    #: 这里只有与审批值完全一致才允许（不能用推单参数改写）。
    promised_date: date | None = None


async def _perform_push(
    session: AsyncSession,
    user: CurrentUser,
    request: Request,
    jst_order_id: int,
    *,
    trigger: str,
    raise_error: bool,
) -> tuple[dict[str, Any] | None, str | None]:
    """调用幂等推单并写审计；审批自动推送时失败只返回提示，不回滚已完成的审批。"""
    try:
        result = await mes_service.push_order(session, jst_order_id=jst_order_id)
    except AppError as error:
        if raise_error:
            raise
        await session.rollback()
        return None, error.message
    except MesError as error:
        mapped = mes_service.mes_error_to_app_error(error)
        if raise_error:
            raise mapped from error
        await session.rollback()
        return None, mapped.message
    except Exception as error:
        mapped = mes_service.mes_error_to_app_error(error)
        if raise_error:
            raise mapped from error
        await session.rollback()
        return None, mapped.message
    await write_audit(
        session,
        operator_id=user.id,
        action="mes_push_order",
        business_type="order",
        business_id=jst_order_id,
        after={
            "pushed": result["pushed"],
            "already_pushed": result["already_pushed"],
            "recovered": result.get("recovered", False),
            "mes_order_id": result.get("mes_order_id"),
            "document_no": result.get("document_no"),
            "state": result.get("state"),
            "order_no": result.get("order_no"),
            "trigger": trigger,
        },
        ip=client_ip(request),
    )
    await session.commit()
    return result, None


async def _ensure_can_decide(
    session: AsyncSession, user: CurrentUser, jst_order_id: int
) -> dict[str, Any]:
    """审批/退回前的角色、自查与可见性检查；返回当前详情供后续提示。"""
    detail = await mes_service.get_plan_detail(session, user, jst_order_id)
    roles = set(user.roles)
    if "admin" not in roles and "sales_manager" not in roles:
        raise AppError(
            ErrorCode.FORBIDDEN,
            "仅销售主管或管理员可审批 MES 待发份额",
            403,
        )
    plan = detail.get("plan")
    if (
        "admin" not in roles
        and isinstance(plan, dict)
        and plan.get("submitted_by") == user.id
    ):
        raise AppError(
            ErrorCode.FORBIDDEN,
            "不能审批自己提交的份额，请由其他销售主管或管理员审批",
            403,
        )
    return detail


@router.get("/integrations/mes/readiness")
async def mes_readiness(
    user: CurrentUser = Depends(require_permission("order:view")),
):
    return ok(
        {
            **mes_service.readiness(),
            "receiving_factory": mes_service._receiving_factory(),
        }
    )


@router.get("/integrations/mes/queue")
async def mes_queue(
    status: str | None = Query(
        None, pattern="^(all|pending|submitted|approved|pushed|not_required)$"
    ),
    keyword: str | None = Query(None, max_length=100),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    user: CurrentUser = Depends(require_permission("order:view")),
    session: AsyncSession = Depends(get_db),
):
    return ok(
        await mes_service.list_queue(
            session,
            user,
            status=status,
            keyword=keyword,
            page=page,
            page_size=page_size,
        )
    )


@router.get("/integrations/mes/queue/{jst_order_id}")
async def mes_plan_detail(
    jst_order_id: int,
    user: CurrentUser = Depends(require_permission("order:view")),
    session: AsyncSession = Depends(get_db),
):
    return ok(await mes_service.get_plan_detail(session, user, jst_order_id))


@router.put("/integrations/mes/queue/{jst_order_id}")
async def mes_plan_save(
    jst_order_id: int,
    payload: MesPlanSaveRequest,
    request: Request,
    user: CurrentUser = Depends(require_permission("order:manage")),
    session: AsyncSession = Depends(get_db),
):
    await mes_service.save_plan(
        session,
        jst_order_id=jst_order_id,
        promised_date=payload.promised_date,
        lines=[line.model_dump() for line in payload.lines],
        operator_id=user.id,
        ip=client_ip(request),
    )
    detail = await mes_service.get_plan_detail(session, user, jst_order_id)
    return ok(detail, "原行份额草稿已保存")


@router.post("/integrations/mes/queue/{jst_order_id}/submit")
async def mes_plan_submit(
    jst_order_id: int,
    request: Request,
    user: CurrentUser = Depends(require_permission("order:manage")),
    session: AsyncSession = Depends(get_db),
):
    await receipt_or_404(session, user, jst_order_id)
    await mes_service.submit_plan(
        session,
        jst_order_id=jst_order_id,
        operator_id=user.id,
        ip=client_ip(request),
    )
    detail = await mes_service.get_plan_detail(session, user, jst_order_id)
    return ok(detail, "份额已提交主管审批")


@router.post("/integrations/mes/queue/{jst_order_id}/approve")
async def mes_plan_approve(
    jst_order_id: int,
    request: Request,
    user: CurrentUser = Depends(require_permission("order:manage")),
    session: AsyncSession = Depends(get_db),
):
    await _ensure_can_decide(session, user, jst_order_id)
    plan = await mes_service.approve_plan(
        session,
        jst_order_id=jst_order_id,
        operator_id=user.id,
        ip=client_ip(request),
    )
    push_result: dict[str, Any] | None = None
    push_error: str | None = None
    if plan.status == PLAN_APPROVED:
        push_result, push_error = await _perform_push(
            session,
            user,
            request,
            jst_order_id,
            trigger="approval",
            raise_error=False,
        )
    elif plan.status == PLAN_NOT_REQUIRED:
        push_error = None
    detail = await mes_service.get_plan_detail(session, user, jst_order_id)
    if plan.status == PLAN_NOT_REQUIRED:
        message = "审批通过：全部为外仓或待分配，无工厂份额，无需推送 MES"
    elif push_result and push_result.get("pushed"):
        message = "审批通过并已推送 MES"
    elif push_result and push_result.get("already_pushed"):
        message = "审批通过：订单已存在 MES 映射，未重复建单"
    else:
        message = f"审批通过，但推送未完成：{push_error or '请稍后点重新推送'}"
    return ok(
        {"detail": detail, "push": push_result, "push_error": push_error},
        message,
    )


@router.post("/integrations/mes/queue/{jst_order_id}/reject")
async def mes_plan_reject(
    jst_order_id: int,
    payload: MesRejectRequest,
    request: Request,
    user: CurrentUser = Depends(require_permission("order:manage")),
    session: AsyncSession = Depends(get_db),
):
    await _ensure_can_decide(session, user, jst_order_id)
    await mes_service.reject_plan(
        session,
        jst_order_id=jst_order_id,
        remark=payload.remark,
        operator_id=user.id,
        ip=client_ip(request),
    )
    detail = await mes_service.get_plan_detail(session, user, jst_order_id)
    return ok(detail, "已退回修改")


@router.post("/integrations/mes/orders/{jst_order_id}/push")
async def mes_push_order(
    jst_order_id: int,
    request: Request,
    payload: MesPushRequest | None = None,
    user: CurrentUser = Depends(require_permission("order:manage")),
    session: AsyncSession = Depends(get_db),
):
    receipt = await receipt_for_order(session, user, jst_order_id)
    if receipt is None:
        raise AppError(ErrorCode.NOT_FOUND, "未找到可见的 CRM 正式下单回执，不能推 MES", 404)
    promised = payload.promised_date if payload is not None else None
    try:
        result = await mes_service.push_order(
            session,
            jst_order_id=jst_order_id,
            promised_date=promised,
        )
    except AppError:
        raise
    except MesError as error:
        raise mes_service.mes_error_to_app_error(error) from error
    except Exception as error:
        raise mes_service.mes_error_to_app_error(error) from error
    await write_audit(
        session,
        operator_id=user.id,
        action="mes_push_order",
        business_type="order",
        business_id=jst_order_id,
        after={
            "pushed": result["pushed"],
            "already_pushed": result["already_pushed"],
            "recovered": result.get("recovered", False),
            "mes_order_id": result.get("mes_order_id"),
            "document_no": result.get("document_no"),
            "state": result.get("state"),
            "order_no": result.get("order_no"),
            "trigger": "manual",
        },
        ip=client_ip(request),
    )
    await session.commit()
    return ok(result, result["message"])


@router.get("/integrations/mes/orders/{jst_order_id}/status")
async def mes_order_status(
    jst_order_id: int,
    user: CurrentUser = Depends(require_permission("order:view")),
    session: AsyncSession = Depends(get_db),
):
    receipt = await receipt_for_order(session, user, jst_order_id)
    if receipt is None:
        raise AppError(ErrorCode.NOT_FOUND, "未找到可见的 CRM 正式下单回执", 404)
    return ok(await mes_service.get_local_status(session, jst_order_id))


@router.post("/integrations/mes/orders/{jst_order_id}/query")
async def mes_query_order(
    jst_order_id: int,
    user: CurrentUser = Depends(require_permission("order:view")),
    session: AsyncSession = Depends(get_db),
):
    receipt = await receipt_for_order(session, user, jst_order_id)
    if receipt is None:
        raise AppError(ErrorCode.NOT_FOUND, "未找到可见的 CRM 正式下单回执", 404)
    try:
        remote = await mes_service.query_order(session, jst_order_id=jst_order_id)
    except AppError:
        raise
    except MesError as error:
        raise mes_service.mes_error_to_app_error(error) from error
    except Exception as error:
        raise mes_service.mes_error_to_app_error(error) from error
    return ok(remote)


@router.get("/integrations/mes/materials")
async def mes_materials(
    page: int = Query(1, ge=1),
    page_size: int = Query(100, ge=1, le=200),
    published_after: str | None = Query(None, max_length=50),
    user: CurrentUser = Depends(require_permission("order:view")),
):
    try:
        result: dict[str, Any] = await mes_service.fetch_materials(
            page=page,
            page_size=page_size,
            published_after=published_after,
        )
    except AppError:
        raise
    except MesError as error:
        raise mes_service.mes_error_to_app_error(error) from error
    except Exception as error:
        raise mes_service.mes_error_to_app_error(error) from error
    return ok(result)


async def receipt_or_404(session: AsyncSession, user: CurrentUser, jst_order_id: int) -> dict:
    receipt = await receipt_for_order(session, user, jst_order_id)
    if receipt is None:
        raise AppError(ErrorCode.NOT_FOUND, "未找到可见的 CRM 正式下单回执，不能处理 MES 待发", 404)
    return receipt