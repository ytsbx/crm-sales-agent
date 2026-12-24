"""定制询价库接口（领导模块③：产品知识库 · 定制询价类）。"""

from datetime import UTC, datetime

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import idempotency
from app.core.audit import write_audit
from app.core.database import get_db
from app.core.deps import CurrentUser, client_ip, require_permission
from app.core.errors import AppError, ErrorCode
from app.core.response import ok, page_data, paginate
from app.core.timebase import to_business
from app.modules.customer.model import Customer
from app.modules.file.model import BusinessFile, FileRecord
from app.modules.inquiry import service as svc
from app.modules.inquiry.model import CustomInquiry
from app.modules.inquiry.schema import (
    CustomInquiryCreate,
    CustomInquiryQuoteRequest,
    CustomInquiryRevise,
    CustomInquiryUpdate,
)
from app.modules.user.model import User

from app.modules.inquiry import progress, review
from app.modules.dingtalk.model import OaInstance

router = APIRouter(tags=["CustomInquiry"])
router.include_router(review.router)


async def _ctx_names(session: AsyncSession, rows: list[CustomInquiry], *, viewer_id: int) -> dict[int, dict]:
    customer_ids = [r.customer_id for r in rows if r.customer_id]
    creator_ids = [r.created_by for r in rows if r.created_by]
    customer_names: dict[int, str] = {}
    if customer_ids:
        rows_ = await session.execute(
            select(Customer.id, Customer.name).where(Customer.id.in_(customer_ids))
        )
        customer_names = {cid: name for cid, name in rows_.all()}
    creator_names: dict[int, str] = {}
    if creator_ids:
        rows_ = await session.execute(select(User.id, User.name).where(User.id.in_(creator_ids)))
        creator_names = {uid: name for uid, name in rows_.all()}
    approved = await svc.approved_prices(session, rows)
    reviews = {v.inquiry_id: v for v in (await session.scalars(select(OaInstance).where(
        OaInstance.provider.in_(['crm','self_oa']), OaInstance.oa_type == 'inquiry',
        OaInstance.inquiry_id.in_([r.id for r in rows])).order_by(OaInstance.id))).all()} if rows else {}
    recorded = await svc.inquiry_approval_ids(session, [r.id for r in rows])
    quote_links = await svc.linked_quotes_for(session, [r.id for r in rows], viewer_id=viewer_id) if rows else {}
    return {
        r.id: {
            "crm_review": ({"status": reviews[r.id].status, "result": reviews[r.id].result}
                           if r.id in reviews and reviews[r.id].provider == "crm" else None),
            "oa_review_status": (reviews[r.id].status if r.id in reviews and reviews[r.id].provider == "self_oa" else None),
            "oa_price_approved": r.id in approved,
            "has_inquiry_approval": r.id in recorded,
            "customer_name": customer_names.get(r.customer_id),
            "creator_name": creator_names.get(r.created_by),
            "linked_quotes": quote_links.get(r.id, []),
        }
        for r in rows
    }


@router.get("/custom-inquiries")
async def list_inquiries(
    status: str | None = None,
    keyword: str | None = None,
    opportunity_id: int | None = None,
    customer_id: int | None = None,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=200),
    user: CurrentUser = Depends(require_permission("quote:view")),
    session: AsyncSession = Depends(get_db),
    inquiry_id: int | None = None,
    stage: str | None = None,
    archived: bool | None = None,
):
    stmt = svc.not_deleted(select(CustomInquiry))
    if archived is not None:
        stmt = stmt.where(CustomInquiry.status == "archived" if archived else CustomInquiry.status != "archived")
    if inquiry_id is not None:
        stmt = stmt.where(or_(CustomInquiry.id == inquiry_id, CustomInquiry.root_id == inquiry_id))
    if opportunity_id is not None:
        stmt = stmt.where(CustomInquiry.opportunity_id == opportunity_id)
    if customer_id is not None:
        stmt = stmt.where(CustomInquiry.customer_id == customer_id)
    if status:
        svc.ensure_status(status)
        stmt = stmt.where(CustomInquiry.status == status)
    if keyword:
        # 下拉里显示的是「需求编号 · 标题」，所以编号也要能搜 —— 只搜标题时，
        # 用户照着编号找第 101 条以后的需求永远搜不到（服务端搜索 + 下拉的入口）。
        _kw = keyword.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        stmt = stmt.where(or_(
            CustomInquiry.title.ilike(f"%{_kw}%", escape="\\"),
            CustomInquiry.inquiry_no.ilike(f"%{_kw}%", escape="\\"),
        ))
    stmt = await svc.apply_scope(stmt, user, session)
    stmt = stmt.order_by(CustomInquiry.id.desc())
    stmt, stage_expr = progress.with_progress(stmt, user.id)
    if stage:
        stmt = stmt.where(stage_expr == stage)
    total = await session.scalar(select(func.count()).select_from(stmt.order_by(None).subquery()))
    pairs = (await session.execute(stmt.offset((page - 1) * page_size).limit(page_size))).all()
    rows = [row for row, _ in pairs]
    ctx = await _ctx_names(session, rows, viewer_id=user.id)
    ids = [row.id for row in rows]
    samples = await progress.sample_progress(session, user, ids)
    linked = await progress.linked_ids(session, [r.id for r in rows if _owns_inquiry(user, r)])
    return ok(
        page_data(
            [dict(svc.serialize(r, **ctx.get(r.id, {})), progress=state,
                  sample_progress=samples.get(r.id, []),
                  can_recycle=_owns_inquiry(user, r) and r.id not in linked) for r, state in pairs],
            total,
            page,
            page_size,
        )
    )


@router.get("/custom-inquiries/status-summary")
async def status_summary(
    user: CurrentUser = Depends(require_permission("quote:view")),
    session: AsyncSession = Depends(get_db),
):
    stmt = await svc.apply_scope(svc.not_deleted(select(CustomInquiry.id)), user, session)
    query, _ = progress.with_progress(stmt, user.id)
    grouped = query.subquery()
    counts = dict((await session.execute(select(grouped.c.progress, func.count())
                                         .group_by(grouped.c.progress))).all())
    return ok([{"status": key, "label": label, "count": counts.get(key, 0)}
               for key, label in progress.LABELS.items()])


@router.post("/custom-inquiries")
async def create_inquiry(
    payload: CustomInquiryCreate,
    request: Request,
    user: CurrentUser = Depends(require_permission("quote:manage")),
    session: AsyncSession = Depends(get_db),
):
    request_key = idempotency.request_key_from(request, payload.request_key)
    reservation = None
    if request_key:
        key_fields = payload.model_dump(exclude={"request_key"})
        if not payload.requested_delivery_date:
            key_fields.pop("requested_delivery_date")
        reservation = await idempotency.reserve(
            session, user_id=user.id, action="inquiry:create", request_key=request_key,
            payload=key_fields, result_type="inquiry",
        )
        if reservation.should_replay:
            await svc.get_visible_or_404(session, user, reservation.replay_id)
            return reservation.replay_payload
    customer_id = await svc.validate_links(session, user, customer_id=payload.customer_id,
                                           opportunity_id=payload.opportunity_id,
                                           contact_id=payload.contact_id)
    extra = {}
    if payload.oa_draft:
        extra["oa_draft"] = payload.oa_draft.model_dump()
    if payload.requested_delivery_date:
        extra["requested_delivery_date"] = payload.requested_delivery_date.isoformat()
    inquiry = CustomInquiry(
        # 需求编号（场景09）：定制件在打样投产前没有 SKU，报价与打样要靠
        # 这个编号指向同一条需求，否则"这张报价是从哪来的"无从追溯
        inquiry_no=await svc.generate_inquiry_no(session),
        title=payload.title.strip(),
        description=payload.description,
        customer_id=customer_id,
        opportunity_id=payload.opportunity_id,
        contact_id=payload.contact_id,
        quantity=payload.quantity,
        target_price=payload.target_price,
        remark=payload.remark,
        status="open",
        created_by=user.id,
        extra=extra or None,
    )
    session.add(inquiry)
    await session.flush()
    await write_audit(
        session,
        operator_id=user.id,
        action="create",
        business_type="custom_inquiry",
        business_id=inquiry.id,
        after=svc.serialize(inquiry),
        ip=client_ip(request),
    )
    result = ok(svc.serialize(inquiry), "定制询价已记录")
    if reservation is not None:
        await idempotency.complete(session, reservation, result_payload=result, result_id=inquiry.id)
    await session.commit()
    return result


@router.post("/custom-inquiries/{inquiry_id}/create-quote")
async def create_quote_from_inquiry(
    inquiry_id: int,
    payload: CustomInquiryQuoteRequest,
    request: Request,
    user: CurrentUser = Depends(require_permission("quote:manage")),
    session: AsyncSession = Depends(get_db),
):
    """从定制需求直接发起报价（§3.1/场景09）。

    定制件投产前没有 SKU，报价中心按 SKU 选品选不到它；这个出口把
    从需求直接生成含定制明细的报价草稿。
    """
    inquiry = await svc.get_visible_or_404(session, user, inquiry_id)
    created = await svc.create_quote_from_inquiry(
        session,
        inquiry=inquiry,
        user=user,
        unit_cost=payload.unit_cost,
        quoted_price=payload.quoted_price,
        quantity=payload.quantity,
        item_name=payload.item_name,
        spec_snapshot=payload.spec_snapshot,
        valid_until=payload.valid_until,
    )
    quote, version, item = created["quote"], created["version"], created["item"]
    await write_audit(
        session,
        operator_id=user.id,
        action="create_quote",
        business_type="custom_inquiry",
        business_id=inquiry.id,
        after={
            "quote_id": quote.id,
            "quote_no": quote.quote_no,
            "version_id": version.id,
            "inquiry_no": inquiry.inquiry_no,
            "quoted_price": str(item.quoted_price),
        },
        ip=client_ip(request),
    )
    await session.commit()
    return ok(
        {
            "quote_id": quote.id,
            "quote_no": quote.quote_no,
            "quote_status": quote.status,
            "is_draft": quote.status == "draft",
            "notice": "内部报价草稿已生成，原需求保留供追溯；正式对外报价前须完成天初 OA 核价/报价复核",
            "version_id": version.id,
            "opportunity_id": None,
            "inquiry_no": inquiry.inquiry_no,
            # 直接把"这一价是不是低了"告诉界面，省得销售回报价页才发现要审批
            "quoted_price": item.quoted_price,
            "quoted_price_exact": format(item.quoted_price, 'f'),
            "minimum_price": (
                item.minimum_price_snapshot
                if item.minimum_price_snapshot is not None
                else None
            ),
            "minimum_price_exact": (
                format(item.minimum_price_snapshot, 'f')
                if item.minimum_price_snapshot is not None
                else None
            ),
            "approval_required": item.approval_required,
        },
        f"已按需求 {inquiry.inquiry_no or inquiry.id} 生成报价 {quote.quote_no}",
    )


@router.patch("/custom-inquiries/{inquiry_id}")
async def update_inquiry(
    inquiry_id: int,
    payload: CustomInquiryUpdate,
    request: Request,
    user: CurrentUser = Depends(require_permission("quote:manage")),
    session: AsyncSession = Depends(get_db),
):
    inquiry = await svc.get_visible_or_404(session, user, inquiry_id)
    await session.execute(select(CustomInquiry).where(
        CustomInquiry.id == (inquiry.root_id or inquiry.id)
    ).with_for_update())
    await session.refresh(inquiry)
    if inquiry.deleted_at is not None:
        raise AppError(ErrorCode.NOT_FOUND, "这一版已被删除", 404)
    await svc.get_visible_or_404(session, user, inquiry_id)
    if payload.expected_updated_at is not None and to_business(payload.expected_updated_at) != to_business(
        inquiry.updated_at or inquiry.created_at
    ):
        raise AppError(ErrorCode.VERSION_CONFLICT, "同事已修改这份草稿。请核对最新内容后再保存。", 409)
    data = payload.model_dump(exclude_unset=True, exclude={"expected_updated_at", "opportunity_id"})
    if await review.frozen(session, inquiry.id):
        if set(data) - {"factory_price", "factory_prices", "status"} or (data.get("status") and inquiry.id not in await svc.approved_prices(session,[inquiry])):
            raise review.conflict("审批中或已通过的询价无法修改原始资料")
    if {"factory_price", "factory_prices"} & data.keys():
        await svc.require_price_approval(session, inquiry)
        if "factory_price" in data and (inquiry.extra or {}).get("factory_prices"):
            raise review.conflict("工厂报价已更新，请刷新页面后编辑明细")
        await svc.lock_quote_source(session, inquiry, viewer_id=user.id)
        if payload.factory_prices:
            data["factory_prices"] = [
                {"spec": p.spec, "price": format(p.price, "f"), "note": p.note}
                for p in payload.factory_prices
            ]
    if "status" in data and data["status"] is not None:
        svc.ensure_status(data["status"])
    # 改归属同样要过数据范围：不然先把需求建在自己客户上、再 PATCH 客户/商机编号，
    # 一样能把别人的客户与商机挂进来（创建路径的校验挡不住这一步）
    if any(field in data for field in ("customer_id", "opportunity_id", "contact_id")):
        existing_customer = (
            data["customer_id"] if "customer_id" in data else inquiry.customer_id
        )
        if existing_customer is None and inquiry.opportunity_id is not None:
            existing_customer = inquiry.customer_id
            if existing_customer is None:
                raise AppError(ErrorCode.PARAM_ERROR, "历史需求缺少客户归属，请先选择客户", 422)
        existing_contact = (
            data["contact_id"] if "contact_id" in data else inquiry.contact_id
        )
        validated_customer = await svc.validate_links(
            session, user, customer_id=existing_customer,
            opportunity_id=None, contact_id=existing_contact,
        )
        data["customer_id"] = validated_customer
    # 字段归属（口径 2026-10-04）：链级字段（客户/联系人/商机/对接报价员）对整条
    # 需求生效，写到链条每一版；版本级字段（标题/描述/数量/目标价/状态/备注）只许
    # 改当前版——历史版本已被新版取代，直接改它等于"悄悄改历史"，要改请走修订。
    from app.modules.inquiry.model import CHAIN_FIELDS

    chain_data = {k: v for k, v in data.items() if k in CHAIN_FIELDS}
    if any(getattr(inquiry,k) != v for k,v in chain_data.items()):
        root = inquiry.root_id or inquiry.id
        if await session.scalar(select(OaInstance.id).join(CustomInquiry, CustomInquiry.id == OaInstance.inquiry_id).where(
                (CustomInquiry.id == root) | (CustomInquiry.root_id == root), OaInstance.provider.in_(['crm','self_oa']),
                OaInstance.oa_type == 'inquiry', OaInstance.status.in_(['pending','approved','submitting','needs_review'])).limit(1)):
            raise review.conflict("已有审批记录，无法变更客户或对接信息")
    version_data = {k: v for k, v in data.items() if k not in CHAIN_FIELDS}
    extra_fields = {"oa_draft", "requested_delivery_date", "factory_price", "factory_prices"} & version_data.keys()
    if extra_fields:
        extra = {**(inquiry.extra or {})}
        if prices := version_data.get("factory_prices"):
            extra.pop("factory_price", None)
            if len(prices) == 1:
                extra["factory_price"] = prices[0]["price"]
        for field in extra_fields:
            value = version_data.pop(field)
            if field == "requested_delivery_date" and value is not None:
                value = value.isoformat()
            if field == "factory_price" and value is not None:
                value = format(value, "f")
            extra[field] = value
        version_data["extra"] = extra
    if version_data and inquiry.superseded_at is not None:
        raise AppError(
            ErrorCode.STATUS_NOT_ALLOWED,
            "这是已被新版取代的历史版本，内容不能直接改；请到最新版上改，"
            "或对最新版发起修订",
            409,
        )
    before = {
        field: getattr(inquiry, field)
        for field in ("target_price", "quantity")
        if field in version_data and version_data[field] != getattr(inquiry, field)
    }
    updated_at = datetime.now(UTC)
    if chain_data:
        root_id = inquiry.root_id or inquiry.id
        chain_rows = (
            await session.execute(
                svc.not_deleted(select(CustomInquiry)).where(
                    (CustomInquiry.id == root_id) | (CustomInquiry.root_id == root_id)
                )
            )
        ).scalars().all()
        for row in chain_rows:
            for field, value in chain_data.items():
                setattr(row, field, value)
            row.updated_at = updated_at
    for field, value in version_data.items():
        setattr(inquiry, field, value)
    if version_data:
        inquiry.updated_at = updated_at
    await session.flush()
    await session.refresh(inquiry)
    await write_audit(
        session,
        operator_id=user.id,
        action="update",
        business_type="custom_inquiry",
        business_id=inquiry.id,
        before=before or None,
        after=svc.serialize(inquiry),
        ip=client_ip(request),
    )
    await session.commit()
    return ok(svc.serialize(inquiry), "已保存")


def _owns_inquiry(user, row):
    return "admin" in user.roles or row.created_by == user.id


@router.get("/recycle-bin/inquiries")
async def recycled_inquiries(
    keyword: str | None = Query(None, max_length=200),
    page: int = Query(1, ge=1), page_size: int = Query(20, ge=1, le=200),
    user: CurrentUser = Depends(require_permission("quote:manage")),
    session: AsyncSession = Depends(get_db),
):
    stmt = select(CustomInquiry).where(CustomInquiry.deleted_at.is_not(None))
    if "admin" not in user.roles:
        stmt = stmt.where(CustomInquiry.created_by == user.id)
    if keyword:
        stmt = stmt.where(or_(CustomInquiry.title.icontains(keyword, autoescape=True),
                              CustomInquiry.inquiry_no.icontains(keyword, autoescape=True)))
    stmt = await svc.apply_scope(stmt, user, session)
    rows, total = await paginate(session, stmt.order_by(CustomInquiry.deleted_at.desc(), CustomInquiry.id.desc()), page, page_size)
    return ok(page_data([dict(id=r.id, inquiry_no=r.inquiry_no, title=r.title,
                              version=r.version, deleted_at=to_business(r.deleted_at)) for r in rows],
                        total, page, page_size))


async def _locked_version(session, user, identity, *, deleted):
    stmt = await svc.apply_scope(select(CustomInquiry).where(CustomInquiry.id == identity), user, session)
    row = await session.scalar(stmt)
    if not row or not _owns_inquiry(user, row):
        raise AppError(ErrorCode.NOT_FOUND, "未找到可操作的询价", 404)
    root_id = row.root_id or row.id
    for key in dict.fromkeys((root_id, identity)):
        row = await session.scalar(select(CustomInquiry).where(CustomInquiry.id == key)
                                   .with_for_update().execution_options(populate_existing=True))
        if row is None:
            raise AppError(ErrorCode.NOT_FOUND, "询价版本不存在", 404)
    if not _owns_inquiry(user, row) or (row.deleted_at is not None) != deleted:
        raise review.conflict("询价状态已变更，请刷新后重试")
    return row


@router.post("/custom-inquiries/{inquiry_id}/restore")
async def restore_inquiry(
    inquiry_id: int, request: Request,
    user: CurrentUser = Depends(require_permission("quote:manage")),
    session: AsyncSession = Depends(get_db),
):
    row = await _locked_version(session, user, inquiry_id, deleted=True)
    row.deleted_at = None
    await session.flush()
    await svc.refresh_chain_current_state(session, row.root_id or row.id, stamp=svc.now())
    await write_audit(session, operator_id=user.id, action="restore", business_type="custom_inquiry",
                      business_id=row.id, ip=client_ip(request))
    await session.commit()
    return ok(None, "询价已恢复")


@router.delete("/custom-inquiries/{inquiry_id}")
async def delete_inquiry(
    inquiry_id: int, request: Request,
    user: CurrentUser = Depends(require_permission("quote:manage")),
    session: AsyncSession = Depends(get_db),
):
    from app.modules.quote.model import QuoteItem
    from app.modules.sample.model import SampleItem
    from app.modules.oa.inquiry import latest_inquiry_row

    inquiry = await _locked_version(session, user, inquiry_id, deleted=False)
    root_id = inquiry.root_id or inquiry.id
    if inquiry.source_insight_id is not None:
        raise review.conflict("新品洞察的原始询价仅支持归档")
    latest = await latest_inquiry_row(session, inquiry.id, for_update=True)
    if latest and latest.status in progress.BLOCKED:
        raise review.conflict("审批尚未结束，请先撤回或核对审批结果")
    for model, label in ((QuoteItem, "报价"), (SampleItem, "样品申请")):
        if await session.scalar(select(model.id).where(model.inquiry_id == inquiry.id).limit(1)):
            raise review.conflict(f"已关联{label}，请使用归档保留记录")
    inquiry.deleted_at = svc.now()
    await session.flush()
    # 删掉一版之后"当前有效版"可能换人：把整条链重新点一遍名（第十二批 12.6）。
    # 删掉 V2 后 V1 就该拿掉"已被新版取代"标记、重新成为当前版 —— 否则会留下
    # "V1 说自己被取代了，可取代它的 V2 已经删掉"这种对不上号的状态。
    await svc.refresh_chain_current_state(session, root_id, stamp=svc.now())
    await write_audit(
        session,
        operator_id=user.id,
        action="delete",
        business_type="custom_inquiry",
        business_id=inquiry.id,
        ip=client_ip(request),
    )
    await session.commit()
    return ok(None, "已删除")


@router.post("/custom-inquiries/{inquiry_id}/revise")
async def revise_inquiry(
    inquiry_id: int,
    payload: CustomInquiryRevise,
    request: Request,
    user: CurrentUser = Depends(require_permission("quote:manage")),
    session: AsyncSession = Depends(get_db),
):
    """客户改了要求 → 新增一版（版本号 +1、留修订说明），旧版原样保留。

    §3.3："客户改了三次要求，系统只留最新一版，看不出怎么变的"——这一把修的就是它。
    """
    old = await svc.get_visible_or_404(session, user, inquiry_id)
    root_id = old.root_id or old.id
    # 链级锁：锁住链条首版这一行，把同一条需求上的所有修订串成一条队（锁到 commit
    # 才放）。后到的请求会一直等到锁释放，拿到锁后再重新读一遍、重新判断 ——
    # 所以并发不会生成两个"下一版"（第十二批 12.6）。
    await session.execute(
        select(CustomInquiry)
        .where(CustomInquiry.id == root_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    await session.refresh(old)
    latest = await review.latest_inquiry_row(session,old.id)
    if latest and latest.provider in ('crm','self_oa') and latest.status in ('pending','submitting','needs_review'):
        raise review.conflict("请在本轮审批结束后修订")
    if old.deleted_at is not None:
        # 等到锁的这段时间里，这一版可能已经被别人删了。
        raise AppError(ErrorCode.NOT_FOUND, "这一版已被删除", 404)

    chain = (CustomInquiry.id == root_id) | (CustomInquiry.root_id == root_id)

    # ① 能不能对这一版再修订 —— 看它是不是这条需求**当前有效的那一版**
    #    （还活着的版本里编号最大的那个）。历史版只能看，要改请在当前版上改。
    #    这里**只算活着的版本**：删掉 V2 之后，"活着的"里最大是 V1，V1 于是
    #    重新成为当前版 —— 正好允许"以 V1 为基础生成 V3"。
    max_active = (
        await session.execute(
            svc.not_deleted(select(func.max(CustomInquiry.version))).where(chain)
        )
    ).scalar_one_or_none()
    if max_active is not None and (old.version or 1) < int(max_active):
        raise AppError(
            ErrorCode.STATUS_NOT_ALLOWED,
            f"只能对当前版（v{int(max_active)}）再修订；当前这条是 v{old.version or 1}，"
            f"版本只增不改，请到当前版上发起修订",
            409,
        )

    # ② 新版本编几号 —— 取**整条链历史最大编号 + 1**，**把已删除的版本也算进来**。
    #    这是 12.6 的关键：删掉 V2 之后，"2 号"在页面上看不见了，但在库里还占着
    #    （唯一索引 uq_custom_inquiries_chain_version 不看删除标记）。若只按"活着的"
    #    最大号 +1，就会又编出 2 号 —— 既撞唯一索引报 500，也等于复用了已删版本的号。
    max_ever = (
        await session.execute(select(func.max(CustomInquiry.version)).where(chain))
    ).scalar_one_or_none()
    next_version = int(max_ever or 0) + 1

    # 编号跟着**需求**走，不跟着版本走：v2 是同一需求的新一版，换号会让
    # 已发出的报价断在中间。历史数据没有 root 号时才补取一个（迁移前的行）。
    chain_no = old.inquiry_no
    if chain_no is None and old.root_id:
        root = await session.get(CustomInquiry, old.root_id)
        chain_no = root.inquiry_no if root else None
    if chain_no is None:
        chain_no = await svc.generate_inquiry_no(session)
        # 补号时把首版一起补上：否则首版停在 NULL，同一 root 会出现"两条各一套编号"。
        old.inquiry_no = chain_no

    quantity = payload.quantity if payload.quantity is not None else old.quantity
    if quantity is not None and (quantity <= 0 or quantity % 1):
        raise AppError(ErrorCode.PARAM_ERROR, "原询价数量不是正整数，请填写新版订购件数", 400)
    await svc.get_visible_or_404(session, user, inquiry_id)
    if payload.expected_updated_at and to_business(payload.expected_updated_at) != to_business(old.updated_at or old.created_at):
        raise AppError(ErrorCode.VERSION_CONFLICT, "原询价已更新，请重新打开修订窗口", 409)
    extra = {k: v for k, v in (old.extra or {}).items() if k not in {"factory_price", "factory_prices"}}
    if payload.oa_draft is not None:
        extra["oa_draft"] = payload.oa_draft.model_dump()

    # 只从原版取文件。锁住原件与关联，新版独立挂载，取消修订无需清理临时文件。
    file_type = "inquiry"
    links = (await session.execute(
        select(BusinessFile, FileRecord.mime_type)
        .join(FileRecord, BusinessFile.file_id == FileRecord.id)
        .where(BusinessFile.business_type == file_type, BusinessFile.business_id == old.id)
        .order_by(FileRecord.id).with_for_update()
    )).all()
    images = {link.file_id for link, mime in links
              if link.category != "oa_attachment" and (mime or "").startswith("image/")}
    attachments = {link.file_id for link, _ in links if link.category == "oa_attachment"}
    retained = images if payload.retained_image_ids is None else set(payload.retained_image_ids)
    selected = set((extra.get("oa_draft") or {}).get("attachment_file_ids") or [])
    if not retained <= images or not selected <= attachments:
        raise review.conflict("原询价的图片或附件已变更，请重新核对")
    if (images or attachments) and not (user.has("file:view") and user.has("file:manage")):
        raise AppError(ErrorCode.DATA_SCOPE_DENIED, "修订含图片或附件的询价需要文件查看和管理权限", 403)
    new_version = CustomInquiry(
        inquiry_no=chain_no,
        title=payload.title or old.title,
        description=payload.description if "description" in payload.model_fields_set else old.description,
        customer_id=old.customer_id,
        contact_id=old.contact_id,
        opportunity_id=None,
        oa_quote_user_id=old.oa_quote_user_id,
        oa_quote_user_name=old.oa_quote_user_name,
        quantity=quantity,
        target_price=(
            payload.target_price if payload.target_price is not None else old.target_price
        ),
        # **来源必须跟着走**（2026-10-06 修）：这里原来三项都没复制，
        # 于是 `origin` 回落成模型默认的 `customer`——一条"内部开发需求"
        # 只要被修订一次，性质就变成了普通客户询价，而 `apply_scope` 对
        # "没挂客户的客户询价"是放行的，**等于修订一下就对全体同事开放了**。
        # 这是权限泄露，不是显示问题。
        origin=old.origin,
        # `extra` 里存的是结构化来源（insight_id / insight_source /
        # insight_target_customer）。不复制的话，修订后的版本看不出它是从哪条
        # 洞察转来的，而"这条需求怎么来的"正是内部开发需求唯一的价值锚点。
        extra=extra or None,
        # `source_insight_id` **刻意不复制**：它在迁移 a3f7c1e5b9d2 里带
        # 部分唯一索引（一个洞察只能转出一条需求），复制过来会直接撞唯一约束。
        # 它属于**链级**属性，留在链条首版上；回链要显示时通过 `extra.insight_id`
        # 或沿 root_id 找首版，两者都在（前者已随 extra 复制过来）。
        status="open",
        remark=payload.remark if payload.remark is not None else old.remark,
        # 版本号取"链内历史最大 + 1"（含已删除的），见上面 next_version 的说明。
        version=next_version,
        root_id=old.root_id or old.id,
        # 修订记录要能看出这一版从哪来（第十二批 12.6）：删掉 V2 之后以 V1 生成
        # V3，只写"v1→v3"没人知道中间跳过的那版是怎么回事。用户自己填了说明就
        # 保留他的话；没填就自动写上"以 V1 为基础生成 V3"。
        revision_note=(
            payload.revision_note
            if (payload.revision_note or "").strip()
            else f"以 V{old.version or 1} 为基础生成 V{next_version}"
        ),
        created_by=user.id,
    )
    session.add(new_version)
    await session.flush()
    for link, _ in links:
        if link.category == "oa_attachment" or link.file_id in retained:
            session.add(BusinessFile(
                business_type=file_type, business_id=new_version.id, file_id=link.file_id,
                category=link.category, remark=link.remark,
            ))
    # 旧版打上"已被新版取代"。历史版本永不覆盖，但要能一眼看出哪版是旧的。
    old.superseded_at = svc.now()
    await write_audit(
        session,
        operator_id=user.id,
        action="revise",
        business_type="custom_inquiry",
        business_id=new_version.id,
        after={
            "from_id": old.id,
            # 明确记下"从第几版来"（第十二批 12.6）：删掉 V2 后以 V1 生成 V3，
            # 只看编号从 1 跳到 3 看不出中间那一版是怎么回事，记上基础版本才说得清。
            "from_version": old.version or 1,
            "version": new_version.version,
            "revision_note": new_version.revision_note,
        },
        ip=client_ip(request),
    )
    await session.commit()
    return ok(svc.serialize(new_version), f"已生成 v{new_version.version}，旧版保留")


@router.get("/custom-inquiries/{inquiry_id}/history")
async def inquiry_history(
    inquiry_id: int,
    user: CurrentUser = Depends(require_permission("quote:view")),
    session: AsyncSession = Depends(get_db),
):
    """整条修订链：从 v1 到最新，按版本升序（先看最早的原始要求）。

    **逐版本按同一套可见性规则过滤**（2026-10-06 修）。原来只校验入口那一版的
    权限、随后把整条链原样返回——于是只要能看见链条上**任意一版**，就能把
    更早的受限版本一起读出来。典型的走法：内部开发需求的 V1 被某一版修成了
    普通客户询价（见 `revise_inquiry` 那个已修的 bug），拿可见的 V2 进来，
    整条链连同 V1 的内部资料一并返回。

    链条上各版本来就应该同源（`origin` 现在会跟着修订走），这里的过滤是
    **第二道防线**：即使数据因为历史原因同链不同源，也只返回看得到的那几版。
    """
    current = await svc.get_visible_or_404(session, user, inquiry_id)
    root_id = current.root_id or current.id
    # **已删除的版本也要列出来**（第十二批 12.6）：删掉 V2 后若只显示 V1 与 V3，
    # 用户会以为系统吃掉了一个号。列出来并标"已删除"（见 serialize 的 is_deleted /
    # version_state_label），"为什么不复用 2 号"就一目了然。
    stmt = select(CustomInquiry).where(
        (CustomInquiry.id == root_id) | (CustomInquiry.root_id == root_id)
    )
    stmt = await svc.apply_scope(stmt, user, session)
    rows = (
        await session.execute(
            stmt.order_by(CustomInquiry.version.asc(), CustomInquiry.id.asc())
        )
    ).scalars().all()
    ctx = await _ctx_names(session, rows, viewer_id=user.id)
    return ok([svc.serialize(r, **ctx.get(r.id, {})) for r in rows])


@router.get("/custom-inquiries/{inquiry_id}")
async def get_inquiry(
    inquiry_id: int,
    user: CurrentUser = Depends(require_permission("quote:view")),
    session: AsyncSession = Depends(get_db),
):
    """单条详情（前端修订表单用它回填当前版内容）。"""
    inquiry = await svc.get_visible_or_404(session, user, inquiry_id)
    ctx = await _ctx_names(session, [inquiry], viewer_id=user.id)
    return ok(svc.serialize(inquiry, **ctx.get(inquiry.id, {})))
