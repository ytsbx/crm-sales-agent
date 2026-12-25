"""独立 MES 联调接口（不进现有聚水潭 ERP 流程）。

本地联调时把 MES_BASE_URL/KEY/SECRET 指向本机模拟 MES 或测试 MES 即可；
生产部署时只改配置，不改这套接口路径。

  GET  /integrations/mes/readiness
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
from app.modules.quote.jst_order_submit import receipt_for_order

router = APIRouter(tags=["MES"])


class MesPushRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    #: 交期必须由业务确认后传入；报价单目前没有结构化交期字段，不自动猜。
    promised_date: date


@router.get("/integrations/mes/readiness")
async def mes_readiness(
    user: CurrentUser = Depends(require_permission("order:view")),
):
    return ok(mes_service.readiness())


@router.post("/integrations/mes/orders/{jst_order_id}/push")
async def mes_push_order(
    jst_order_id: int,
    payload: MesPushRequest,
    request: Request,
    user: CurrentUser = Depends(require_permission("order:manage")),
    session: AsyncSession = Depends(get_db),
):
    receipt = await receipt_for_order(session, user, jst_order_id)
    if receipt is None:
        raise AppError(ErrorCode.NOT_FOUND, "未找到可见的 CRM 正式下单回执，不能推 MES", 404)
    try:
        result = await mes_service.push_order(
            session,
            jst_order_id=jst_order_id,
            promised_date=payload.promised_date,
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
            "mes_order_id": result.get("mes_order_id"),
            "document_no": result.get("document_no"),
            "state": result.get("state"),
            "order_no": result.get("order_no"),
            "promised_date": payload.promised_date.isoformat(),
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