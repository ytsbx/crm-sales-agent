"""CRM 员工只读数据接口。只接受经 OA 验证的 CRM 会话，不复用归档服务账号。"""
from datetime import UTC, date, datetime, timedelta

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from sqlalchemy import func, select

from app.core.config import settings
from app.core.data_scope import scoped_owner_ids
from app.core.database import get_db
from app.core.deps import get_current_user
from app.core.draft_visibility import draft_scope
from app.core.response import ok
from app.core.timebase import now_business, today_business
from app.modules.analytics.customer_margin import margin_report
from app.modules.order.jst_order_read import assigned_orders_stmt
from app.modules.order.jst_order_store import JstOrder, confirmed_outbound_filters, shipment_order_key
from app.modules.quote.jst_order_submit import order_progress
from app.modules.quote.model import Quote, QuoteVersion
from app.modules.shipment.model import JstShipment
from .sales_facts import sales_facts
from .source_mapping import MissingEvidence, quote_line_reviews, shipment_facts

router = APIRouter(prefix="/oa/employee")


async def employee(response: Response, user=Depends(get_current_user)):
    # load_active_session 已向 OA 复查绑定、会话和授权版本。
    identity = user.oa_identity or {}
    revision = identity.get("platform_binding_revision")
    if not (settings.identity_platform_bindings_enabled and type(revision) is int and revision > 0
            and settings.oa_employee_view_enabled and settings.oa_oidc_enabled
            and settings.oa_tenant_id and identity.get("tenant_id") == settings.oa_tenant_id
            and identity.get("subject") and user.sid):
        raise HTTPException(403, "请通过已绑定的 OA 账号访问")
    response.headers["Cache-Control"] = "private, no-store"
    return user


def require(user, *permissions):
    if not all(user.has(p) for p in permissions):
        raise HTTPException(403, "没有对应 CRM 权限")


async def orders(session, owners, page, size):
    key = shipment_order_key()
    stmt = (select(key.label("root"), func.count().label("batches"),
                   func.max(JstShipment.io_date).label("last_ship"))
            .select_from(JstShipment).outerjoin(JstOrder, JstOrder.order_id == JstShipment.o_id)
            .where(*confirmed_outbound_filters(), key > 0))
    if owners is not None:
        stmt = stmt.where(JstShipment.o_id.in_(assigned_orders_stmt(owners)))
    stmt = stmt.group_by(key).order_by(func.max(JstShipment.io_date).desc(), key.desc())
    rows = (await session.execute(stmt.offset((page-1)*size).limit(size+1))).all()
    return dict(more=len(rows) > size, items=[
        dict(order_no=str(r.root), batches=r.batches, last_ship=r.last_ship)
        for r in rows[:size]])


async def quotes(session, user, owners, page, size, quote_no=None):
    scope = None if owners is None else Quote.owner_id.in_(owners)
    stmt = (select(Quote.id, Quote.current_version_id, Quote.quote_no, Quote.status, QuoteVersion.version_no,
                   QuoteVersion.currency, QuoteVersion.total_amount)
            .join(QuoteVersion, QuoteVersion.id == Quote.current_version_id)
            .where(Quote.deleted_at.is_(None), QuoteVersion.quote_id == Quote.id,
                   draft_scope(Quote, user.id, scope), draft_scope(QuoteVersion, user.id))
            .order_by(Quote.updated_at.desc(), Quote.id.desc()))
    if quote_no is not None:
        stmt = stmt.where(Quote.quote_no == quote_no.strip())
    rows = (await session.execute(stmt.offset((page-1)*size).limit(size+1))).all()
    progress = {}
    if user.has("order:view"):
        progress = await order_progress(session, {r.id: r.current_version_id for r in rows[:size]})
    return dict(more=len(rows) > size, items=[
        dict(order_no=progress.get(r.id, (None, None))[0], order_progress=progress.get(r.id, (None, None))[1],
             id=str(r.id), quote_no=r.quote_no, version=r.version_no, status=r.status,
             amount=str(r.total_amount) if r.currency == "CNY" else None,
             error=None if r.currency == "CNY" else "仅支持人民币")
        for r in rows[:size]])


@router.get("/overview")
async def overview(user=Depends(employee), session=Depends(get_db),
                   order_page: int = Query(1, ge=1, le=100000),
                   quote_no: str | None = Query(None, min_length=1, max_length=64),
                   quote_page: int = Query(1, ge=1, le=100000)):
    owners = await scoped_owner_ids(session, user)
    data = {"at": now_business(), "can_compare": user.has("quote:view") and user.has("price:manage")}
    if user.has("order:view"):
        data["orders"] = await orders(session, owners, order_page, 20)
    if user.has("quote:view"):
        data["quotes"] = await quotes(session, user, owners, quote_page, 20, quote_no)
    data["can_sales"] = user.has("customer:view") and user.has("order:view")
    return ok(data)


def reporting_period(start, end):
    today = today_business()
    if start is None and end is None:
        start, end = today.replace(day=1), today + timedelta(days=1)
    if not start or not end or not 0 < (end-start).days <= 366 or end > today + timedelta(days=1):
        raise HTTPException(422, "请指定有效的起止日期，结束日不计入")
    return start, end


def page_rows(rows, page, fields):
    offset = (page - 1) * 20
    return dict(total_rows=len(rows), page=page, more=offset + 20 < len(rows),
                items=[{key: str(row[key]) if key == "customer_id" else row[key] for key in fields}
                       for row in rows[offset:offset + 20]])


@router.get("/customers")
async def customers(user=Depends(employee), session=Depends(get_db), start: date | None = None,
                    end: date | None = None, page: int = Query(1, ge=1, le=100000)):
    require(user, "customer:view", "order:view")
    start, end = reporting_period(start, end)
    report = await margin_report(session, date_from=start, date_to=end - timedelta(days=1), user=user)
    ranking = report["contribution"]
    fields = ["customer_id", "name", "net_sales", "refund", "refund_rate", "period_repeats", "share", "gross"]
    return ok(dict(start=start, end=end, unit="CNY", unassigned=ranking["unassigned"],
                   net_sales=ranking["total"], restricted=ranking["restricted"],
                   refund_total=str(report["refund_total"]),
                   missing_dates=report["missing_created_count"], can_margin=True,
                   **page_rows(ranking["rows"], page, fields)))


@router.get("/customers/{customer_id}/orders")
async def customer_orders(customer_id: int, user=Depends(employee), session=Depends(get_db),
                          start: date | None = None, end: date | None = None,
                          page: int = Query(1, ge=1, le=100000)):
    require(user, "customer:view", "order:view")
    if not 0 < customer_id < 2**63:
        raise HTTPException(422, "客户编号无效")
    start, end = reporting_period(start, end)
    # 沿用贡献明细的出库粒度，分批发货时整单金额与退款仅在首批计入。
    report = await margin_report(session, date_from=start, date_to=end - timedelta(days=1),
                                 user=user, customer_id=customer_id)
    fields = ["order_id", "io_id", "created", "net_sales", "refund", "gross"]
    return ok(dict(start=start, end=end, unit="CNY", customer_id=str(customer_id),
                   can_margin=True, **page_rows(report["items"], page, fields)))


@router.get("/sales-net")
async def sales(user=Depends(employee), session=Depends(get_db),
                start: date | None = None, end: date | None = None):
    require(user, "customer:view", "order:view")
    start, end = reporting_period(start, end)
    facts = await sales_facts(session, user=user, period_start=start, period_end=end)
    return ok(dict(start=start, end=end, **facts))


@router.get("/quotes/{quote_id}/comparison")
async def compare(quote_id: int, base: int, current: int, user=Depends(employee), session=Depends(get_db)):
    require(user, "quote:view", "price:manage")
    if not (0 < base < current < 2**53 and 0 < quote_id < 2**63):
        raise HTTPException(422, "请核对报价版本")
    try:
        rows = await quote_line_reviews(session, user=user, quote_id=quote_id, base_version=base,
                                        current_version=current, revision=current, as_of=datetime.now(UTC))
    except (ValueError, PermissionError):
        raise HTTPException(404, "缺少可见的人民币核价凭证") from None
    return ok([dict(base_lines=list(map(str, r.base_ids)), current_lines=list(map(str, r.current_ids)),
                    reason=r.reason, comparison=r.comparison.model_dump(mode="json") if r.comparison else None)
               for r in rows])


@router.get("/orders/{order_id}/shipment")
async def shipment(order_id: int, user=Depends(employee), session=Depends(get_db)):
    require(user, "order:view")
    if not 0 < order_id < 2**63:
        raise HTTPException(422, "订单号无效")
    try:
        facts = await shipment_facts(session, user=user, order_id=order_id)
    except (MissingEvidence, PermissionError):
        raise HTTPException(404, "无可见的完整出库凭证") from None
    except ValueError:
        raise HTTPException(422, "请核对币种和明细，仅支持人民币") from None
    return ok([dict(line=str(line), sku=r["sku"], unit=r["unit"], quantity=str(r["qty"]),
                    shipped=str(r["shipped"])) for line, r in facts.items()])
