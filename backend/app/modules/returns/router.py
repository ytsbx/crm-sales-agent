"""旧退货申请的内部校验，生产应用不挂载该路由。"""



from fastapi import APIRouter, Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import idempotency
from app.core.database import get_db
from app.core.deps import CurrentUser, client_ip, require_permission
from app.core.response import ok
from app.modules.order.service import get_visible_order
from app.modules.returns import service as svc
from app.modules.returns.schema import (
    ReturnCreate,
)

router = APIRouter(tags=["销售退货"])

@router.post("/orders/{order_id}/returns")
async def create_return(
    order_id: int,
    payload: ReturnCreate,
    request: Request,
    user: CurrentUser = Depends(require_permission("order:manage")),
    session: AsyncSession = Depends(get_db),
):
    order = await get_visible_order(session, user, order_id, for_update=True)
    request_key = idempotency.request_key_from(request, payload.request_key)
    reservation = None
    if request_key:
        reservation = await idempotency.reserve(
            session, user_id=user.id, action="sales_return:create",
            request_key=request_key, payload={"order_id": order_id, **payload.model_dump(exclude={"request_key"})},
            result_type="sales_return",
        )
        if reservation.should_replay:
            original = await svc.get_visible_return(session, user, reservation.replay_payload["id"])
            return ok(await svc.serialize_return(session, original), "售后申请此前已提交，已返回原记录")

    row = await svc.create_return(
        session, user, order, payload, ip=client_ip(request)
    )
    data = await svc.serialize_return(session, row)
    if reservation is not None:
        await idempotency.complete(session, reservation, result_payload={"id": row.id}, result_id=row.id)
    await session.commit()
    return ok(
        data,
        f"售后申请 {row.return_no} 已提交，退款总额 {row.total_amount:.2f} 元，等待主管审核",
    )
