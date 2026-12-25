"""线索中心接口（对齐 03-API §6）。"""

from datetime import UTC, datetime
from hashlib import sha256
import json

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit import write_audit
from app.core.database import get_db
from app.core.deps import CurrentUser, client_ip, ensure_permission, require_permission
from app.core.errors import AppError, ErrorCode
from app.core.response import ok, page_data, paginate
from app.modules.contact_util import (
    create_contact_for_customer,
    find_contact_in_customer,
    find_duplicate_customers,
)
from app.modules.customer.model import Contact, Customer
from app.modules.lead import service as svc
from app.modules.lead.model import Lead
from app.modules.lead.schema import (
    LeadAssign,
    LeadBatchAssign,
    LeadConvert,
    LeadCreate,
    LeadDiscard,
    LeadUpdate,
)

router = APIRouter(tags=["Lead"])


@router.get("/leads")
async def list_leads(
    keyword: str | None = None,
    status: str | None = None,
    source: str | None = None,
    owner_id: int | None = None,
    mine: bool = False,
    unassigned: bool = False,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=200),
    user: CurrentUser = Depends(require_permission("lead:view")),
    session: AsyncSession = Depends(get_db),
):
    # 「我的线索」= 我参与的：兼容旧参数 owner_id，并在 mine=1 时取当前用户
    if mine:
        owner_id = user.id
    stmt = await svc.apply_data_scope(
        svc.build_lead_stmt(
            keyword=keyword,
            status=status,
            source=source,
            owner_id=owner_id,
            unassigned=unassigned,
            # 归档线索按既有语义已软删进回收站；只在主动筛选「已归档」时带出，
            # 默认首页不展示已转客户和已归档线索。
            include_deleted=status == "invalid",
            hide_closed=not status,
        ),
        user,
        session,
    )
    rows, total = await paginate(session, stmt, page, page_size)
    owners = await svc.owner_names(session, [lead.owner_id for lead in rows])
    from app.modules.lead.followers import followers_map

    followers = await followers_map(session, [lead.id for lead in rows])
    items = [
        svc.serialize_lead(
            lead,
            owner_name=owners.get(lead.owner_id) if lead.owner_id else None,
            followers=followers.get(lead.id, []),
        )
        for lead in rows
    ]
    return ok(page_data(items, total, page, page_size))


@router.post("/leads")
async def create_lead(
    payload: LeadCreate,
    request: Request,
    user: CurrentUser = Depends(require_permission("lead:create")),
    session: AsyncSession = Depends(get_db),
):
    data = payload.model_dump()
    # 指定负责人是**分配**动作，不是创建动作 —— 有"建线索"不等于有"分配线索"。
    # 少了这扇门，业务员（有 create、无 assign）建线索时带一个 `owner_id`
    # 就等于完成了变相分配：页面上的"分配线索"按钮他看不见，接口这条路却通着
    # （第十批 10.3）。口径（2026-10-08 定）：有"分配线索"权限的人可以分给
    # 任何人（含跨部门）——分配**不看数据范围**，所以这里不再用 `ensure_in_scope`。
    owner_id = data.pop("owner_id", None)
    if owner_id is not None:
        ensure_permission(user, "lead:assign")
    lead = Lead(**data, created_by=user.id, status="following")
    session.add(lead)
    await session.flush()
    # 建线索的人自动成为跟进人；不再设置负责人
    from app.modules.lead.followers import add_lead_followers

    await add_lead_followers(
        session, lead.id, [user.id], source="creator", created_by=user.id
    )
    if owner_id is not None:
        # 旧参数兼容：创建时指定的人现在作为共同跟进人加入
        await svc.assign_lead(
            session,
            lead,
            to_user_id=owner_id,
            operator_id=user.id,
            reason="创建线索时加入跟进人",
        )
    await write_audit(
        session,
        operator_id=user.id,
        action="create",
        business_type="lead",
        business_id=lead.id,
        after=svc.serialize_lead(lead),
        ip=client_ip(request),
    )
    await session.commit()
    return ok(svc.serialize_lead(lead), "线索已创建")


@router.get("/leads/{lead_id}")
async def get_lead(
    lead_id: int,
    user: CurrentUser = Depends(require_permission("lead:view")),
    session: AsyncSession = Depends(get_db),
):
    lead = await svc.get_visible_lead(session, user, lead_id)
    owners = await svc.owner_names(session, [lead.owner_id])
    from app.modules.lead.followers import followers_map

    followers = await followers_map(session, [lead.id])
    return ok(svc.serialize_lead(
        lead,
        owner_name=owners.get(lead.owner_id) if lead.owner_id else None,
        followers=followers.get(lead.id, []),
    ))


@router.patch("/leads/{lead_id}")
async def update_lead(
    lead_id: int,
    payload: LeadUpdate,
    request: Request,
    user: CurrentUser = Depends(require_permission("lead:create")),
    session: AsyncSession = Depends(get_db),
):
    lead = await svc.get_visible_lead(session, user, lead_id)
    before = svc.serialize_lead(lead)
    for field, value in payload.model_dump(exclude_unset=True).items():
        setattr(lead, field, value)
    await session.flush()
    await write_audit(
        session,
        operator_id=user.id,
        action="update",
        business_type="lead",
        business_id=lead.id,
        before=before,
        after=svc.serialize_lead(lead),
        ip=client_ip(request),
    )
    await session.commit()
    return ok(svc.serialize_lead(lead), "已保存")


@router.post("/leads/{lead_id}/assign")
async def assign_lead(
    lead_id: int,
    payload: LeadAssign,
    request: Request,
    user: CurrentUser = Depends(require_permission("lead:assign")),
    session: AsyncSession = Depends(get_db),
):
    lead = await svc.lock_lead(session, user, lead_id)
    from app.modules.lead.followers import active_follower_ids

    before = await active_follower_ids(session, lead.id)
    await svc.assign_lead(
        session, lead, to_user_id=payload.owner_id, operator_id=user.id, reason=payload.reason
    )
    await session.flush()
    await write_audit(
        session,
        operator_id=user.id,
        action="add_follower",
        business_type="lead",
        business_id=lead.id,
        before={"follower_ids": before},
        after={"follower_id": payload.owner_id, "reason": payload.reason},
        ip=client_ip(request),
    )
    await session.commit()
    return ok(svc.serialize_lead(lead), "已加入跟进人")


@router.post("/leads/batch-assign")
async def batch_assign_leads(
    payload: LeadBatchAssign,
    request: Request,
    user: CurrentUser = Depends(require_permission("lead:assign")),
    session: AsyncSession = Depends(get_db),
):
    """批量分配线索（03-API §6）。

    与单条分配共用 `svc.assign_lead`，所以分配历史、通知与"不能分配给停用账号"
    这些规则都一致。单条失败不影响其余：返回成功/跳过清单，
    让操作的人知道哪几条没成、为什么。

    **批量不是绕过数据范围的旁路**：逐条走 `svc.assert_lead_visible`，
    与单条 `get_visible_lead` 同一口径 —— 越权的那条按"无权分配"跳过，
    **不改任何数据**，也不会因为"批量"就悄悄改成。
    结果里 `reason` 与 `code` 成对给出，和单条入口的拒绝原因一致。

    每条用 **SAVEPOINT** 包起来：某条中途失败时只回滚这一条，
    不会把前面成功的一起带走，也不会留下"历史写了、负责人没改"的半截状态。
    """
    if not payload.lead_ids:
        raise AppError(ErrorCode.REQUIRED_FIELD_MISSING, "lead_ids 不能为空", 422)
    # 去重但保持顺序，避免重复 id 造成重复记历史
    unique_ids = list(dict.fromkeys(payload.lead_ids))

    assigned: list[int] = []
    skipped: list[dict] = []
    for lead_id in sorted(unique_ids):
        try:
            async with session.begin_nested():  # SAVEPOINT：这一条失败只回滚这一条
                lead = await svc.lock_lead(session, user, lead_id)
                await svc.assign_lead(
                    session,
                    lead,
                    to_user_id=payload.owner_id,
                    operator_id=user.id,
                    reason=payload.reason or "批量分配",
                )
        except AppError as error:
            # 逐条报出"为什么没成"，且 code 与单条入口一致，
            # 前端不用为批量单独写一套文案
            skipped.append(
                {"lead_id": lead_id, "reason": error.message, "code": error.code}
            )
            continue
        assigned.append(lead_id)

    await write_audit(
        session,
        operator_id=user.id,
        action="batch_assign",
        business_type="lead",
        business_id=None,
        after={"follower_id": payload.owner_id, "added": len(assigned), "skipped": len(skipped)},
        ip=client_ip(request),
    )
    await session.commit()
    message = f"已加入 {len(assigned)} 条线索的跟进人"
    if skipped:
        message += f"，跳过 {len(skipped)} 条"
    input_order = {lead_id: index for index, lead_id in enumerate(unique_ids)}
    assigned.sort(key=input_order.__getitem__)
    skipped.sort(key=lambda row: input_order[row["lead_id"]])
    return ok({"assigned": assigned, "skipped": skipped}, message)


@router.post("/leads/{lead_id}/claim")
async def claim_lead(
    lead_id: int,
    request: Request,
    user: CurrentUser = Depends(require_permission("lead:view")),
    session: AsyncSession = Depends(get_db),
):
    """领取线索。

    与公海页面的 `POST /public-pool/leads/{id}/claim` 走**同一个服务函数**
    （`svc.claim_lead`）：行锁、可领取状态（已转客户/已归档的不能领）、
    幂等、报错文案全部一致。此前两处各写一份，只判"有没有负责人"。
    """
    lead, claimed = await svc.claim_lead(session, user, lead_id, reason="线索池领取")
    if claimed:
        await write_audit(
            session,
            operator_id=user.id,
            action="claim",
            business_type="lead",
            business_id=lead.id,
            before={"follower": False},
            after={"follower": True},
            ip=client_ip(request),
        )
    await session.commit()
    return ok(
        svc.serialize_lead(lead),
        "已加入跟进" if claimed else f"你已经在跟进线索「{lead.name}」",
    )


@router.post("/leads/{lead_id}/release")
async def release_lead(
    lead_id: int,
    request: Request,
    user: CurrentUser = Depends(require_permission("lead:view")),
    session: AsyncSession = Depends(get_db),
):
    lead = await svc.lock_lead(session, user, lead_id)
    before_status = lead.status
    changed = await svc.remove_follower(session, lead, user.id, operator_id=user.id)
    await write_audit(
        session,
        operator_id=user.id,
        action="remove_follower",
        business_type="lead",
        business_id=lead.id,
        before={"follower_id": user.id, "status": before_status},
        after={"removed": changed},
        ip=client_ip(request),
    )
    await session.commit()
    return ok(svc.serialize_lead(lead), "已移出跟进人" if changed else "你本来就不在跟进人里")


@router.post("/leads/{lead_id}/discard")
async def discard_lead(
    lead_id: int,
    payload: LeadDiscard,
    request: Request,
    user: CurrentUser = Depends(require_permission("lead:assign")),
    session: AsyncSession = Depends(get_db),
):
    lead = await svc.lock_lead(session, user, lead_id)
    if lead.status == "converted":
        raise AppError(ErrorCode.STATUS_NOT_ALLOWED, "已转化的线索不能归档", 422)
    before_status, before_owner = lead.status, lead.owner_id
    svc.mark_discarded(lead, reason=payload.reason)
    await write_audit(
        session,
        operator_id=user.id,
        action="discard",
        business_type="lead",
        business_id=lead.id,
        before={"status": before_status, "owner_id": before_owner},
        after={"reason": payload.reason, "owner_id": lead.owner_id},
        ip=client_ip(request),
    )
    await session.commit()
    return ok(None, "线索已归档")


@router.post("/leads/{lead_id}/deduplicate")
async def deduplicate_lead(
    lead_id: int,
    user: CurrentUser = Depends(require_permission("lead:view")),
    session: AsyncSession = Depends(get_db),
):
    """查重：给出疑似重复的已有客户，供转化时选择关联。"""
    lead = await svc.get_visible_lead(session, user, lead_id)
    # 按调用者的数据范围限定候选：这个函数原来直接捞全库、返回里还带客户名/等级/
    # 负责人，业务员拿名称前缀或手机号就能把全公司客户枚举出来。
    # 跨范围的疑似重复仍有出口——转化或建档时会走"开待裁定单"那条路，由主管裁定。
    from app.core.data_scope import scoped_owner_ids

    candidates = await find_duplicate_customers(
        session,
        company_name=(lead.company_name or '').strip() or (lead.suggested_company or '').strip() or lead.contact_name,
        mobile=lead.mobile,
        owner_ids=await scoped_owner_ids(session, user),
    )
    if candidates:
        from app.modules.shipment.model import JstDrpLink

        ids = {candidate["id"] for candidate in candidates}
        linked = set(await session.scalars(select(JstDrpLink.customer_id).where(JstDrpLink.customer_id.in_(ids))))
        for candidate in candidates:
            candidate["distribution"] = candidate["id"] in linked
    return ok({"candidates": candidates})


async def _contact_preview(session, lead, customer):
    from app.modules.contact_util import mask_contact_value

    personal = customer.customer_type == "个人"
    contacts = []
    if not personal:
        rows = (await session.execute(
            select(Contact).where(Contact.customer_id == customer.id, Contact.deleted_at.is_(None))
            .order_by(Contact.id).execution_options(populate_existing=True)
        )).scalars().all()
        mobile = (lead.mobile or "").strip()
        email = (lead.email or "").strip().lower()
        for row in rows:
            reasons = []
            if mobile and mobile == row.mobile:
                reasons.append("手机号")
            if email and email == row.email:
                reasons.append("邮箱")
            contacts.append(dict(id=row.id, name=row.name, title=row.title,
                                 mobile=mask_contact_value(row.mobile),
                                 email=mask_contact_value(row.email, "email"), reasons=reasons))
    if personal:
        action = "personal"
    elif not (lead.contact_name or lead.mobile):
        action = "skip"
    elif any(c["reasons"] for c in contacts):
        action = "reuse"
    else:
        action = "create"
    result = dict(action=action, contacts=contacts, name=lead.contact_name or "待补姓名",
                  mobile=mask_contact_value(lead.mobile), email=mask_contact_value(lead.email, "email"))
    result["revision"] = sha256(json.dumps([lead.id, customer.id, result], sort_keys=True).encode()).hexdigest()
    return result


@router.get("/leads/{lead_id}/contact-preview")
async def preview_lead_contacts(
    lead_id: int, customer_id: int,
    user: CurrentUser = Depends(require_permission("lead:convert")),
    session: AsyncSession = Depends(get_db),
):
    from app.modules.customer.service import get_visible_customer

    ensure_permission(user, "customer:view")
    lead = await svc.get_visible_lead(session, user, lead_id)
    customer = await get_visible_customer(session, user, customer_id)
    return ok(await _contact_preview(session, lead, customer))


@router.post("/leads/{lead_id}/convert")
async def convert_lead(
    lead_id: int,
    payload: LeadConvert,
    request: Request,
    user: CurrentUser = Depends(require_permission("lead:convert")),
    session: AsyncSession = Depends(get_db),
):
    # ⚠️ 必须先**锁住**这条线索再判状态。无锁判断是**假的幂等**：两个人同时点转化，
    # 都会读到"还没转化"，然后各建一套客户/联系人 —— 锁内重读才算数。
    lead = await svc.lock_lead(session, user, lead_id)
    from app.modules.lead.followers import active_follower_ids

    # 转化前先记下全部共同跟进人：谁点转化都不要紧，转化后这批人要一起
    # 变成客户跟进人，否则「其余加过的人」在客户中心就丢了。
    lead_follower_ids = await active_follower_ids(session, lead.id)
    if lead.status == "converted":
        # 一次线索转化必须幂等（02-ER §21）
        raise AppError(ErrorCode.DUPLICATE_CONVERT, "该线索已经转化过", 409)

    if payload.customer_mode == "existing":
        if not payload.customer_id:
            raise AppError(ErrorCode.REQUIRED_FIELD_MISSING, "请选择要关联的客户")
        customer = await session.get(Customer, payload.customer_id)
        if customer is None or customer.deleted_at is not None:
            raise AppError(ErrorCode.NOT_FOUND, "客户不存在", 404)
        # 只判存在不够：转化会在该客户下**建联系人和商机**（见下面的
        # create_contact_for_customer / create_opportunity_from_lead），
        # 用别人的客户 id 就等于往别人的客户里写数据。与单个客户接口同一口径。
        from app.modules.customer.visibility import (
            assert_customer_in_scope,
            assert_customer_ready_for_business,
        )

        await assert_customer_in_scope(session, user, customer)
        await assert_customer_ready_for_business(session, customer, action="转化线索")
    else:
        name = (payload.customer_name or "").strip()
        if not name:
            raise AppError(ErrorCode.REQUIRED_FIELD_MISSING, "请填写客户名称", 422)
        if payload.customer_type is None:
            raise AppError(ErrorCode.REQUIRED_FIELD_MISSING, "请选择企业或个人客户", 422)
        if payload.customer_type == "企业" and (lead.wecom_contact_id or lead.source == "企业微信"):
            from app.modules.customer.company_identity import company_key, lock_company_keys
            from app.modules.shipment.model import JstDrpLink

            await lock_company_keys(session, [name])
            key = company_key(name)
            distributor_names = await session.scalars(select(Customer.name).where(
                Customer.customer_type.is_distinct_from("个人"), Customer.deleted_at.is_(None),
                select(JstDrpLink.id).where(JstDrpLink.customer_id == Customer.id).exists(),
            ))
            if any(company_key(value) == key for value in distributor_names):
                # The server guard is global. The candidate list above still follows viewer scope.
                raise AppError(ErrorCode.DUPLICATE,
                    "已有同名分销客户，请选择「关联已有客户」。若看不到档案，请联系管理员核对。", 422)

        # 公司是客户主体：撞到同名/相似公司一律人工确认（2026-12-05 主人口径）。
        # 不自动并入 —— 同名不同公司、简称撞全称都会把两家客户悄悄揉成一家，
        # 事后只能靠合并日志拆，所以宁可多一次点击。
        if not payload.duplicate_confirmed:
            from app.core.data_scope import scoped_owner_ids

            suspects = await find_duplicate_customers(
                session,
                company_name=name,
                mobile=lead.mobile,
                customer_type=payload.customer_type,
                owner_ids=await scoped_owner_ids(session, user),
            )
            if suspects:
                raise AppError(
                    ErrorCode.DUPLICATE,
                    f"已有 {len(suspects)} 个疑似同名/相似客户，请改用「关联已有客户」，"
                    "或确认不是同一家后再勾选新建",
                    409,
                )
        # 等级是字典值：转客户时顺手分级，但必须和客户中心同一套校验，
        # 不然能绕过设置页写进一个不存在的等级。
        if payload.level:
            from app.modules.settings import service as settings_service

            await settings_service.ensure_dictionary_value(
                session, type="customer_level", code=payload.level, field_label="客户等级"
            )
        customer = Customer(
            name=name,
            short_name=name if len(name) <= 100 else None,
            customer_type=payload.customer_type,
            country=lead.country or "中国",
            region=lead.region,
            source=lead.source or "其他渠道",
            level=payload.level,
            status="active",
            pool_status="private",
            created_by=user.id,
        )
        session.add(customer)
        await session.flush()

    contact_id = None
    if payload.customer_mode == "existing":
        # 复用还是新建，必须在**同一把客户行锁**里判断并落库（第十批 10.2 复审）。
        #
        # 查重若留在锁外，"两个请求同时查到没有"之后各建一条，去重形同虚设。
        # 锁住客户行（持有到本函数末尾 commit）之后，后到的那个请求会重新查一遍，
        # 就能看见前一个刚建的那条、改为复用它。
        # 新建客户的模式不用锁：那个客户是刚创建的，别人还看不见。
        from app.modules.customer import service as customer_service

        customer = await customer_service.get_visible_customer(
            session, user, customer.id, for_update=True
        )
        if payload.contact_preview is not None:
            ensure_permission(user, "customer:view")
            plan = await _contact_preview(session, lead, customer)
            matches = [c["id"] for c in plan["contacts"] if c["reasons"]]
            if (plan["revision"] != payload.contact_preview or
                    (plan["action"] == "reuse" and payload.reuse_contact_id not in matches) or
                    (plan["action"] != "reuse" and payload.reuse_contact_id is not None)):
                raise AppError(ErrorCode.VERSION_CONFLICT, "联系人信息已变化，请重新核对", 409)
    from app.modules.customer.followers import add_followers

    # 线索上的全部跟进人（负责人 + 共同跟进人 + 转化人）同步成客户跟进人。
    # 关联已有客户时也要加：否则这条线索的同事转完就看不到客户了。
    await add_followers(
        session,
        customer.id,
        {*lead_follower_ids, user.id},
        source="lead_convert",
        created_by=user.id,
    )

    # 个人客户就是本人：手机号/微信/企微标识直接记在客户档案上，
    # 不再另外建一条同名联系人（2026-12-05 口径）。
    if customer.customer_type == "个人":
        if lead.mobile and not customer.phone:
            customer.phone = lead.mobile
        if lead.external_userid and not customer.external_userid:
            customer.external_userid = lead.external_userid

    if payload.reuse_contact_id is not None:
        # 用户明确指定复用哪一条。只接受**已经挂在这个客户下**的 ——
        # 拿别人的联系人 id 过来复用，等于借转化做一次越权的改挂。
        from app.modules.customer import service as customer_service

        contact = await customer_service.get_visible_contact(
            session, user, payload.reuse_contact_id
        )
        if contact.customer_id != customer.id:
            raise AppError(
                ErrorCode.PARAM_ERROR, "要复用的联系人不在这个客户名下", 422
            )
        contact_id = contact.id
    elif (
        payload.create_contact
        and customer.customer_type != "个人"
        and (lead.contact_name or lead.mobile)
    ):
        # 个人客户不建联系人：人就是客户本人，联系方式在 customers 那行上。
        contact_name = (lead.contact_name or "").strip()
        if not contact_name:
            contact_name = customer.name[:64] if customer.customer_type == "个人" else "待补姓名"
        # 建之前先看这个客户下有没有**同号 / 同邮箱**的人，有就复用那一条。
        # 转化预览里查过一次，但预览到提交之间可能又有人录了一遍；提交时不再查，
        # 就会在同一个客户下留下两个"同一个手机号"的联系人。
        existing = await find_contact_in_customer(
            session,
            customer_id=customer.id,
            mobile=lead.mobile,
            email=lead.email,
        )
        if existing is not None:
            contact_id = existing.id
        else:
            contact = await create_contact_for_customer(
                session,
                customer_id=customer.id,
                name=contact_name,
                mobile=lead.mobile,
                email=lead.email,
                owner_id=None,
                source=lead.source or "线索转化",
            )
            contact_id = contact.id

    opportunity_id = None
    # 企微来的线索：把这个人绑到公司下的那条联系人上，并把企微镜像行回写成
    # 「已关联客户」，否则同一个人下次同步又会以「待归一」冒出来。
    if lead.external_userid:
        # 企业客户：人绑到公司下的那条联系人；个人客户：没有联系人，
        # 只把企微镜像挂到客户本身（crm_contact_id 留空），否则同一好友下次同步
        # 又会以「待处理」冒出来。
        if contact_id is not None:
            contact = await session.get(Contact, contact_id)
            if contact is not None and not contact.external_userid:
                contact.external_userid = lead.external_userid
        from app.modules.wecom.model import WeComExternalContact

        mirror = (await session.execute(
            select(WeComExternalContact).where(
                WeComExternalContact.external_userid == lead.external_userid
            )
        )).scalars().first()
        if mirror is not None:
            mirror.crm_customer_id = customer.id
            mirror.crm_contact_id = contact_id
            mirror.normalize_status = "bound"
            mirror.normalized_by = user.id
            mirror.normalized_at = datetime.now(UTC)
            if lead.wecom_contact_id is None:
                lead.wecom_contact_id = mirror.id

    lead.status = "converted"
    lead.converted_customer_id = customer.id
    lead.converted_contact_id = contact_id
    lead.converted_opportunity_id = opportunity_id
    await session.flush()

    await write_audit(
        session,
        operator_id=user.id,
        action="convert",
        business_type="lead",
        business_id=lead.id,
        after={
            "customer_id": customer.id,
            "contact_id": contact_id,
            "opportunity_id": opportunity_id,
        },
        ip=client_ip(request),
    )
    await session.commit()
    return ok(
        {
            "lead": svc.serialize_lead(lead),
            "customer_id": customer.id,
            "contact_id": contact_id,
            "opportunity_id": opportunity_id,
        },
        "线索已转化",
    )
