from fastapi import APIRouter, Depends, Query
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from app.core.database import get_db
from app.core.deps import CurrentUser, require_permission
from app.core.data_scope import scoped_owner_ids
from app.core.draft_visibility import draft_scope
from app.core.response import ok, page_data, paginate
from app.modules.order import drafts
from app.modules.order.model import OrderDraft

router = APIRouter(tags=['Order drafts'])


@router.get('/order-drafts')
async def listing(opportunity_id: int | None = None, customer_id: int | None = None,
                  status: str | None = None,
                  page: int = Query(1, ge=1), page_size: int = Query(20, ge=1, le=100),
                  user: CurrentUser = Depends(require_permission('order:view')), session: AsyncSession = Depends(get_db)):
    stmt = select(OrderDraft)
    owners = await scoped_owner_ids(session, user)
    stmt = stmt.where(draft_scope(OrderDraft, user.id, OrderDraft.owner_id.in_(owners) if owners is not None else None))
    if opportunity_id is not None:
        stmt = stmt.where(OrderDraft.opportunity_id == opportunity_id)
    if customer_id is not None:
        stmt = stmt.where(OrderDraft.customer_id == customer_id)
    if status:
        stmt = stmt.where(OrderDraft.status == status)
    rows, count = await paginate(session, stmt.order_by(OrderDraft.id.desc()), page, page_size)
    return ok(page_data([await drafts.detail(session, row) for row in rows], count, page, page_size))
