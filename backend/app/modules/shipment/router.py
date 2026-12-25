"""出货台账接口：池子列表/详情/认领、买家与分销商对照、同步触发与状态。

权限复用现有码，不新增种子：看=order:view；认领/对照=customer:update 或
customer:assign；手动同步=product:manage（与聚水潭产品同步同一运维角色）。
"""

import logging
from datetime import date, datetime, timedelta
from datetime import date as BoardDate
from typing import Literal

from fastapi import APIRouter, BackgroundTasks, Depends, Query, Response
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.data_scope import scoped_owner_ids
from app.core.database import get_db
from app.core.deps import CurrentUser, ensure_permission, require_permission
from app.core.errors import AppError, ErrorCode
from app.core.response import ok
from app.modules.customer.model import Customer
from app.modules.shipment import service as svc
from app.modules.shipment.schema import (
    BuyerLinkIn, DrpLinkIn, SalesLinkIn, ShipmentClaim, ShipmentPriceChangeIn,
)

router = APIRouter(tags=["出货台账"])
logger = logging.getLogger(__name__)


def _parse_dt(value: str | None) -> datetime | None:
    if not value:
        return None
    from zoneinfo import ZoneInfo
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.strptime(value, fmt).replace(tzinfo=ZoneInfo("Asia/Shanghai"))
        except ValueError:
            continue
    return None


def _parse_dt_end(value: str | None) -> datetime | None:
    """纯日期（YYYY-MM-DD）的截止按含当天整日处理：推到当天末微秒，
    否则 <= 当天0点 会把当天白天的单子全部漏掉（点人看单曾因此空表）。"""
    parsed = _parse_dt(value)
    if parsed is not None and value and len(value.strip()) == 10:
        from datetime import timedelta
        return parsed + timedelta(days=1) - timedelta(microseconds=1)
    return parsed


@router.get("/shipments/sync-status")
async def sync_status(
    user: CurrentUser = Depends(require_permission("order:view")),
    session: AsyncSession = Depends(get_db),
):
    return ok(await svc.sync_status(session))


@router.post("/shipments/sync")
async def trigger_sync(
    background: BackgroundTasks,
    user: CurrentUser = Depends(require_permission("product:manage")),
    session: AsyncSession = Depends(get_db),
):
    from app.core.audit import write_audit
    await write_audit(session, operator_id=user.id, action="shipment_sync_trigger",
                      business_type="jst_shipment", business_id=None, after={})
    await session.commit()
    background.add_task(svc.run_sync_job)
    return ok({"accepted": True})


@router.get("/shipments/links/buyers")
async def list_buyer_links(
    user: CurrentUser = Depends(require_permission("customer:view")),
    session: AsyncSession = Depends(get_db),
    page: int = Query(1, ge=1), page_size: int = Query(50, ge=1, le=200),
):
    from sqlalchemy import func, select
    from app.modules.shipment.model import JstBuyerLink
    stmt = select(JstBuyerLink)
    total = int((await session.execute(select(func.count()).select_from(stmt.subquery()))).scalar_one())
    rows = (await session.execute(stmt.order_by(JstBuyerLink.id.desc())
                                  .offset((page - 1) * page_size).limit(page_size))).scalars().all()
    return ok({"items": [
        {"id": r.id, "shop_id": r.shop_id, "buyer_id": r.buyer_id, "buyer_name": r.buyer_name,
         "customer_id": r.customer_id, "confirmed_by": r.confirmed_by,
         "confirmed_at": r.confirmed_at.isoformat() if r.confirmed_at else None}
        for r in rows
    ], "total": total})


@router.post("/shipments/links/buyers")
async def save_buyer_link(
    body: BuyerLinkIn,
    user: CurrentUser = Depends(require_permission("customer:update", "customer:assign")),
    session: AsyncSession = Depends(get_db),
):
    link = await svc.upsert_buyer_link(session, shop_id=body.shop_id, buyer_id=body.buyer_id,
                                       customer_id=body.customer_id, buyer_name=body.buyer_name,
                                       operator_id=user.id)
    await session.commit()
    return ok({"id": link.id})


@router.get("/shipments/links/drp")
async def list_drp_links(
    user: CurrentUser = Depends(require_permission("customer:view")),
    session: AsyncSession = Depends(get_db),
    page: int = Query(1, ge=1), page_size: int = Query(50, ge=1, le=200),
):
    from sqlalchemy import func, select
    from app.modules.shipment.model import JstDrpLink
    stmt = select(JstDrpLink)
    total = int((await session.execute(select(func.count()).select_from(stmt.subquery()))).scalar_one())
    rows = (await session.execute(stmt.order_by(JstDrpLink.id.desc())
                                  .offset((page - 1) * page_size).limit(page_size))).scalars().all()
    return ok({"items": [
        {"id": r.id, "drp_co_id": r.drp_co_id, "drp_name": r.drp_name,
         "customer_id": r.customer_id, "confirmed_by": r.confirmed_by,
         "confirmed_at": r.confirmed_at.isoformat() if r.confirmed_at else None}
        for r in rows
    ], "total": total})


@router.post("/shipments/links/drp")
async def save_drp_link(
    body: DrpLinkIn,
    user: CurrentUser = Depends(require_permission("customer:update", "customer:assign")),
    session: AsyncSession = Depends(get_db),
):
    link = await svc.upsert_drp_link(session, drp_co_id=body.drp_co_id, customer_id=body.customer_id,
                                     drp_name=body.drp_name, operator_id=user.id)
    await session.commit()
    return ok({"id": link.id})


@router.get("/shipments/links/drp/pending")
async def list_pending_drp_links(
    user: CurrentUser = Depends(require_permission("customer:assign")),
    session: AsyncSession = Depends(get_db),
    page: int = Query(1, ge=1), page_size: int = Query(20, ge=1, le=100),
):
    from app.modules.shipment.drp_archive import pending_partner_links

    ensure_permission(user, "customer:view")
    ensure_permission(user, "order:view")
    return ok(await pending_partner_links(session, user, page=page, page_size=page_size))


@router.post("/shipments/links/drp/confirm")
async def confirm_pending_drp_link(
    body: DrpLinkIn,
    user: CurrentUser = Depends(require_permission("customer:assign")),
    session: AsyncSession = Depends(get_db),
):
    from app.modules.shipment.drp_archive import confirm_partner_link

    ensure_permission(user, "customer:view")
    ensure_permission(user, "order:view")
    result = await confirm_partner_link(session, drp_co_id=body.drp_co_id, customer_id=body.customer_id, user=user)
    await session.commit()
    return ok(result)


@router.get("/shipments")
async def list_shipments(
    user: CurrentUser = Depends(require_permission("order:view")),
    session: AsyncSession = Depends(get_db),
    date_from: str | None = None, date_to: str | None = None,
    status: str | None = None, amount_status: str | None = None,
    attribution: str | None = None, customer_id: int | None = None,
    jst_o_id: int | None = Query(None, gt=0, le=2**63 - 1),
    sales_owner_id: int | None = None, shop_id: str | None = None,
    order_type: str | None = None,
    keyword: str | None = None,
    owner_none: bool = False,
    sales_staff_name: str | None = None,
    staff_blank: bool = False,
    supply_only: bool | None = None,
    exclude_voided: bool = True,
    page: int = Query(1, ge=1), page_size: int = Query(20, ge=1, le=100),
):
    items, total, goods_amount_total = await svc.list_shipments(
        session, date_from=_parse_dt(date_from), date_to=_parse_dt_end(date_to),
        status=status, amount_status=amount_status, attribution=attribution,
        customer_id=customer_id, jst_o_id=jst_o_id, sales_owner_id=sales_owner_id, shop_id=shop_id,
        order_type=order_type, owner_none=owner_none,
        sales_staff_name=sales_staff_name, staff_blank=staff_blank,
        supply_only=supply_only,
        keyword=keyword, page=page, page_size=page_size, exclude_voided=exclude_voided,
    )
    return ok({"items": items, "total": total, "goods_amount_total": str(goods_amount_total)})


@router.get("/shipments/facets")
async def shipment_facets(
    user: CurrentUser = Depends(require_permission("order:view")),
    session: AsyncSession = Depends(get_db),
):
    """筛选行选项源：店铺/单据类型去重＋张数。"""
    return ok(await svc.shipment_facets(session))


@router.get("/shipments/export")
async def export_shipments(
    user: CurrentUser = Depends(require_permission("order:view")),
    session: AsyncSession = Depends(get_db),
    date_from: str | None = None, date_to: str | None = None,
    status: str | None = None, amount_status: str | None = None,
    attribution: str | None = None, customer_id: int | None = None,
    sales_owner_id: int | None = None, shop_id: str | None = None,
    order_type: str | None = None,
    keyword: str | None = None,
    owner_none: bool = False,
    exclude_voided: bool = True,
):
    """按当前筛选导出 CSV（带 BOM，Excel 直接开不乱码）；上限 5000 张防拖库。"""
    import csv
    import io
    items, total, _goods_amount_total = await svc.list_shipments(
        session, date_from=_parse_dt(date_from), date_to=_parse_dt_end(date_to),
        status=status, amount_status=amount_status, attribution=attribution,
        customer_id=customer_id, sales_owner_id=sales_owner_id, shop_id=shop_id,
        order_type=order_type, owner_none=owner_none,
        keyword=keyword, page=1, page_size=5000, exclude_voided=exclude_voided,
    )
    buf = io.StringIO()
    buf.write("\ufeff")
    writer = csv.writer(buf)
    writer.writerow(["出库单号", "出库日期", "店铺", "买家/分销商", "业务员", "客户",
                     "CRM订单", "应付金额", "金额关", "单据状态", "归属"])
    from app.modules.shipment.service import AMOUNT_LABEL_TEXT, ATTR_LABEL_TEXT, STATUS_LABEL_TEXT
    from datetime import datetime as _dtcls
    from decimal import Decimal as _Dec
    from zoneinfo import ZoneInfo as _ZI

    def _fmt_dt(v):
        if not v:
            return ""
        try:
            return _dtcls.fromisoformat(str(v)).astimezone(_ZI("Asia/Shanghai")).strftime("%Y-%m-%d %H:%M")
        except ValueError:
            return str(v)

    def _fmt_amt(v):
        return f"{_Dec(str(v)):.2f}" if v is not None and v != "" else ""

    for r in items:
        writer.writerow([
            r["io_id"], _fmt_dt(r["io_date"]), r["shop_name"] or "",
            r["shop_buyer_id"] or r["receiver_name"] or r["drp_co_id_from"] or r["buyer_id"] or "",
            r["sales_name"] or r["sales_staff_name"] or "", r["customer_name"] or "未归属",
            r["crm_order_no"] or "", _fmt_amt(r["pay_amount"]),
            AMOUNT_LABEL_TEXT.get(r["amount_status"], r["amount_status"]),
            STATUS_LABEL_TEXT.get(r["status"], r["status"]),
            ATTR_LABEL_TEXT.get(r["attribution_status"], r["attribution_status"]),
        ])
    filename = "shipment-ledger.csv"
    return Response(
        content=buf.getvalue(), media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{filename}",
                 "X-Total-Count": str(total)},
    )


def _board_window(day: date | None, end_day: date | None, legacy: str | None = None):
    from zoneinfo import ZoneInfo

    start = _parse_dt(legacy)
    if legacy is not None and (start is None or (day and start.date() != day)):
        raise AppError(ErrorCode.PARAM_ERROR, "建单日期无效", 422)
    if start is None:
        day = day or (datetime.now(ZoneInfo("Asia/Shanghai")).date() - timedelta(days=1))
        start = datetime.combine(day, datetime.min.time(), ZoneInfo("Asia/Shanghai"))
    last = end_day or start.date()
    if last < start.date() or last == date.max:
        raise AppError(ErrorCode.PARAM_ERROR, "建单日期范围无效", 422)
    return start, datetime.combine(last + timedelta(days=1), datetime.min.time(), start.tzinfo)


@router.get("/shipments/daily-board")
async def daily_board(
    user: CurrentUser = Depends(require_permission("order:view")),
    session: AsyncSession = Depends(get_db),
    date: str | None = None,
    include_rankings: bool = False,
    sku_status: Literal["all", "confirmed", "wait"] = "all",
    day: BoardDate | None = None,
    end_day: BoardDate | None = None,
):
    """按出库单建单日期查询，含结束日，默认昨日。"""
    start, end = _board_window(day, end_day, date)
    return ok(await svc.daily_board(
        session, start=start, end=end,
        ranking_user=user, include_rankings=include_rankings, sku_status=sku_status,
    ))



@router.get("/shipments/board-details")
async def shipment_board_details(
    day: date,
    view: Literal["count", "amount", "products", "customers"],
    entry: str = Query(min_length=1, max_length=64),
    supply_only: bool | None = None,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    sku_status: Literal["all", "confirmed", "wait"] = "all",
    drp_co_id: str | None = Query(None, max_length=32),
    user: CurrentUser = Depends(require_permission("order:view")),
    session: AsyncSession = Depends(get_db),
    end_day: date | None = None,
):
    start, end = _board_window(day, end_day)
    return ok(await svc.board_shipments(
        session, user=user, start=start, end=end, view=view,
        entry=entry, supply_only=supply_only, page=page, page_size=page_size,
        sku_status=sku_status, drp_co_id=drp_co_id,
    ))


@router.get("/shipments/claim-queue")
async def list_claim_queue(
    kind: Literal["customer", "owner"],
    user: CurrentUser = Depends(require_permission("order:view")),
    session: AsyncSession = Depends(get_db),
    day: date | None = None,
    keyword: str | None = Query(None, max_length=100),
    supply_only: bool | None = None,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
):
    start = _parse_dt(day.isoformat()) if day else None
    items, total, _ = await svc.list_shipments(
        session, date_from=start,
        date_to=start + timedelta(days=1, microseconds=-1) if start else None,
        supply_only=supply_only, keyword=keyword, page=page, page_size=page_size,
        queue_kind=kind, queue_owner_ids=await scoped_owner_ids(session, user),
    )
    if user.has("product:view"):
        await svc.add_item_previews(session, items)
    # 公共认领池只显示识别所需的线索。
    fields = ("id", "io_id", "o_id", "shop_name", "io_date", "status", "distributor_name",
              "drp_co_id_from", "shop_buyer_id", "receiver_name", "sales_name", "sales_staff_name",
              "sales_owner_id", "items_brief", "item_previews", "order_type", "customer_id")
    # 已挂客户的单也要带出客户名：认领弹窗里要显示「当前客户」并支持改挂/取消归属
    customer_ids = {item.get("customer_id") for item in items if item.get("customer_id")}
    customer_names = {}
    if customer_ids:
        customer_names = {c.id: c.name for c in (await session.execute(
            select(Customer).where(Customer.id.in_(customer_ids)))).scalars().all()}
    return ok({"items": [
        {**{key: item.get(key) for key in fields},
         "customer_name": customer_names.get(item.get("customer_id")),
         "has_customer": item.get("customer_id") is not None}
        for item in items
    ], "total": total})


class QueueClaim(BaseModel):
    version: str | None = None
    kind: Literal["customer", "owner"]
    customer_id: int | None = None
    # 认领到别人名下（管理员帮人指定）；不传就是认领给操作人自己
    sales_owner_id: int | None = None


@router.post("/shipments/claim-queue/{shipment_id}")
async def claim_queue_shipment(
    shipment_id: int,
    body: QueueClaim,
    user: CurrentUser = Depends(require_permission("customer:update", "customer:assign")),
    session: AsyncSession = Depends(get_db),
):
    if not user.has("order:view"):
        raise AppError(ErrorCode.FORBIDDEN, "没有查看订单的权限", 403)
    history = None
    if body.version is not None:
        plan, history = await svc.customer_claim_plan(session, [shipment_id], lock=True)
        if plan["version"] != body.version:
            raise AppError(ErrorCode.VERSION_CONFLICT, "关联范围已变化，请重新核对数量", 409)
    result = await svc.claim_shipment(
        session, shipment_id=shipment_id, customer_id=body.customer_id,
        sales_owner_id=body.sales_owner_id,
        operator_id=user.id, preserve_sales_owner=True, queue_user=user, queue_kind=body.kind, backfill_ids=history,
    )
    await session.commit()
    return ok({"backfilled": result["backfilled"]})


class RebindCustomer(BaseModel):
    customer_id: int | None = None


@router.post("/shipments/{shipment_id}/customer")
async def rebind_shipment_customer(
    shipment_id: int,
    body: RebindCustomer,
    user: CurrentUser = Depends(require_permission("customer:update", "customer:assign")),
    session: AsyncSession = Depends(get_db),
):
    """改挂客户 / 取消客户归属：只改这一张单和它自己的买家对照，不回填历史单。"""
    if not user.has("order:view"):
        raise AppError(ErrorCode.FORBIDDEN, "没有查看订单的权限", 403)
    result = await svc.rebind_customer(
        session, shipment_id=shipment_id, customer_id=body.customer_id, user=user,
    )
    await session.commit()
    return ok(result)


@router.get("/shipments/{shipment_id}")
async def get_shipment(
    shipment_id: int,
    user: CurrentUser = Depends(require_permission("order:view")),
    session: AsyncSession = Depends(get_db),
):
    return ok(await svc.get_shipment(session, shipment_id))


@router.post("/shipments/{shipment_id}/claim")
async def claim_shipment(
    shipment_id: int,
    body: ShipmentClaim,
    user: CurrentUser = Depends(require_permission("customer:update", "customer:assign")),
    session: AsyncSession = Depends(get_db),
):
    result = await svc.claim_shipment(session, shipment_id=shipment_id, customer_id=body.customer_id,
                                      sales_owner_id=body.sales_owner_id, operator_id=user.id,
                                      preserve_sales_owner=True,
                                      backfill_ids=body.backfill_ids)
    await session.commit()
    return ok(result)


@router.post("/shipments/{shipment_id}/items/{item_id}/price")
async def change_shipment_item_price(
    shipment_id: int,
    item_id: int,
    body: ShipmentPriceChangeIn,
    user: CurrentUser = Depends(require_permission("price:manage")),
    session: AsyncSession = Depends(get_db),
):
    """人工改单价：必填原因，全程留痕；不回写聚水潭、不自动改整单口径。"""
    from app.modules.shipment.price_change import change_item_price as do_change
    result = await do_change(session, shipment_id=shipment_id, item_id=item_id,
                             new_price=body.sale_price, reason=body.reason, operator_id=user.id)
    await session.commit()
    return ok(result)


@router.get("/shipments/{shipment_id}/related")
async def list_related_unattributed(
    shipment_id: int,
    day: date | None = None,
    supply_only: bool | None = None,
    kind: Literal["customer", "owner"] | None = None,
    by_created: bool = False,
    user: CurrentUser = Depends(require_permission("order:view")),
    session: AsyncSession = Depends(get_db),
):
    """认领弹窗候选单：同店同买家（无买家号回退同收件人同电话）的其它未归属出库单，只列不改。

    带 day / supply_only 时只列对应日期和渠道内的单，避免把历史几百上千张旧单一起带出来。
    """
    return ok(await svc.related_unattributed(
        session, shipment_id=shipment_id,
        day_start=_parse_dt(day.isoformat()) if day else None,
        supply_only=supply_only,
        kind=kind, by_created=by_created,
    ))


@router.get("/shipments/links/sales")
async def list_sales_links(
    user: CurrentUser = Depends(require_permission("customer:view")),
    session: AsyncSession = Depends(get_db),
    page: int = Query(1, ge=1), page_size: int = Query(50, ge=1, le=200),
):
    """业务员映射字典：待确认的排前面，人工指一次后同名历史单回填。"""
    from sqlalchemy import func, select as sa_select
    from app.modules.shipment.model import JstSalesLink
    from app.modules.user.model import User as UserModel
    stmt = sa_select(JstSalesLink, UserModel.name).outerjoin(UserModel, UserModel.id == JstSalesLink.user_id)
    total = int((await session.execute(
        sa_select(func.count()).select_from(sa_select(JstSalesLink.id).subquery())
    )).scalar_one())
    rows = (await session.execute(
        stmt.order_by(JstSalesLink.user_id.is_(None).desc(), JstSalesLink.id.desc())
        .offset((page - 1) * page_size).limit(page_size)
    )).all()
    return ok({"items": [
        {"id": link.id, "jst_name": link.jst_name, "user_id": link.user_id,
         "user_name": name, "source": link.source,
         "confirmed_at": link.confirmed_at.isoformat() if link.confirmed_at else None}
        for link, name in rows
    ], "total": total})


@router.post("/shipments/links/sales")
async def save_sales_link(
    body: SalesLinkIn,
    user: CurrentUser = Depends(require_permission("customer:update", "customer:assign")),
    session: AsyncSession = Depends(get_db),
):
    result = await svc.confirm_sales_link(session, jst_name=body.jst_name, user_id=body.user_id,
                                          operator_id=user.id)
    await session.commit()
    return ok(result)


class CustomerClaimSelection(BaseModel):
    ids: list[int] = Field(min_length=1)


class CustomerClaimConfirmation(CustomerClaimSelection):
    version: str
    customer_id: int = Field(gt=0)
    sales_owner_id: int | None = Field(default=None, gt=0)
    preserve_sales_owner: bool = True


@router.post("/shipments/customer-claim/preview")
async def preview_customer_claim(
    body: CustomerClaimSelection,
    user: CurrentUser = Depends(require_permission("customer:update", "customer:assign")),
    session: AsyncSession = Depends(get_db),
):
    plan, _ = await svc.customer_claim_plan(session, body.ids)
    return ok(plan)


@router.post("/shipments/customer-claim/confirm")
async def confirm_customer_claim(
    body: CustomerClaimConfirmation,
    user: CurrentUser = Depends(require_permission("customer:update", "customer:assign")),
    session: AsyncSession = Depends(get_db),
):
    result = await svc.confirm_customer_claim(session, body, user.id)
    await session.commit()
    return ok(result)
