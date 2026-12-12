"""客户中心与联系人接口（对齐 03-API §7 / §8）。"""

from datetime import timedelta

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import idempotency
from app.core.audit import write_audit
from app.core.data_scope import scoped_owner_ids
from app.core.database import get_db
from app.core.deps import CurrentUser, client_ip, ensure_permission, require_permission
from app.core.draft_visibility import draft_scope
from app.core.errors import ErrorCode, AppError
from app.core.response import ok, page_data, paginate
from app.core.timebase import now_business, to_business
from app.modules.contact_util import create_contact_for_customer, is_masked_contact_value, take_primary_slot
from app.modules.customer import service as svc
from app.modules.customer import stage, tags as tag_svc
from app.modules.customer.model import Contact, Customer
from app.modules.customer.schema import (
    ContactBindCustomer,
    ContactForCustomerCreate,
    ContactStandaloneCreate,
    ContactUpdate,
    CustomerCreate,
    CustomerRestore,
    CustomerTransfer,
    CustomerUpdate,
    FollowersAdd,
    PoolRelease,
)
from app.modules.settings import service as settings_service

router = APIRouter(tags=["Customer"])

_REACHABLE_CHANNEL_ERROR = "手机号、微信号、阿里巴巴、旺旺名称至少填一项"


def _has_reachable_channel(
    customer: Customer | None = None,
    *,
    mobile: str | None = None,
    phone: str | None = None,
    wechat: str | None = None,
    wangwang: str | None = None,
    alibaba: str | None = None,
    alibaba_shop: str | None = None,
) -> bool:
    """手机号、微信号、阿里巴巴、旺旺名称至少有一个。

    客户档案上的阿里巴巴店铺算一项；联系人自己的手机/微信号/阿里巴巴/旺旺各算一项。
    座机（`contacts.phone`）与邮箱都可填，但不参与这个口径（2026-12-08 主人口径）。
    """
    values = [mobile, phone, wechat, wangwang, alibaba, alibaba_shop]
    if customer is not None:
        values.extend([customer.phone, customer.wechat, customer.alibaba_shop, customer.wangwang])
    return any((value or "").strip() for value in values)


# ---------------------------------------------------------------- 客户

@router.get("/customers")
async def list_customers(
    keyword: str | None = None,
    level: str | None = None,
    status: str | None = None,
    source: str | None = None,
    owner_id: int | None = None,
    mine: bool = False,
    pool_status: str | None = None,
    activity: str | None = None,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=200),
    user: CurrentUser = Depends(require_permission("customer:view")),
    session: AsyncSession = Depends(get_db),
):
    now = now_business()
    active_days = int(await settings_service.get_number(session, "customer_active_days", "days", 30))
    stale_days = int(await settings_service.get_number(session, "customer_stale_days", "days", 30))
    active_cutoff = now - timedelta(days=active_days)
    stale_cutoff = now - timedelta(days=stale_days)
    stmt = await svc.apply_data_scope(svc.not_deleted(svc.build_list_stmt(
        keyword=keyword,
        level=level,
        status=status,
        source=source,
        owner_id=owner_id,
        follower_id=user.id if mine else None,
        pool_status=pool_status,
        activity=activity,
        stale_before=stale_cutoff,
        prioritize_exact_name=True,
        # 标题显示我的企微备注名后，搜索也要能按备注名命中（2026-12-04）
        remark_owner_userid=await svc.my_wecom_userid(session, user.id),
    )), user, session)
    rows, total = await paginate(session, stmt, page, page_size)

    counts = await svc.contact_counts(session, [c.id for c in rows])
    tag_map = await tag_svc.tags_of_customers(session, [c.id for c in rows])
    # 领导六阶段：算出来的字段（订单/打样/报价事实推导），不占人一分钟
    stage_map = await stage.stage_counts_map(session, [c.id for c in rows])
    historical_orders = await stage.historical_order_counts_map(session, [c.id for c in rows])
    current_opportunities = await stage.current_opportunity_counts_map(session, [c.id for c in rows])
    from app.modules.customer.followers import followers_map

    follower_map = await followers_map(session, [c.id for c in rows])
    # 企微客户优先显示「我自己填的备注名」，没有才用昵称（2026-12-04 主人口径）
    remark_names = await svc.my_wecom_remark_names(session, user, [c.id for c in rows])
    # 我名下同名客户：列表里挂个「重名」提示，让本人回企微补备注（2026-12-04）
    duplicate_counts = await svc.my_duplicate_remark_names(session, user)

    def activity_status(customer: Customer) -> str:
        facts = [value for value in (customer.last_followup_at, customer.last_progress_at) if value]
        if not facts:
            return "unknown"
        latest = max(to_business(value) for value in facts)
        if latest >= active_cutoff:
            return "active"
        if latest < stale_cutoff:
            return "stale"
        return "watch"

    from app.modules.contact_util import full_contact_customer_ids

    full_contact_ids = await full_contact_customer_ids(session, user, {c.id for c in rows})

    items = [
        svc.serialize_customer(
            c,
            contact_count=counts.get(c.id, 0),
            tags=tag_map.get(c.id, []),
            stage=stage.derive_stage(*stage_map.get(c.id, (0, 0, 0))),
            historical_order_count=historical_orders.get(c.id, 0),
            recent_order_count=stage_map.get(c.id, (0, 0, 0))[0],
            current_opportunity_count=current_opportunities.get(c.id, 0),
            activity_status=activity_status(c),
            followers=follower_map.get(c.id, []),
            display_name=remark_names.get(c.id),
            display_name_duplicate_count=duplicate_counts.get(c.id, 0),
            contact_full=full_contact_ids is None or c.id in full_contact_ids,
        )
        for c in rows
    ]
    return ok(page_data(items, total, page, page_size))


@router.get("/customers/stage-distribution")
async def customers_stage_distribution(
    user: CurrentUser = Depends(require_permission("customer:view")),
    session: AsyncSession = Depends(get_db),
):
    """六阶段分布：当前数据范围内各阶段客户数（了解/报价/打样/首单/返单/稳定复购）。"""
    stmt = await svc.apply_data_scope(
        svc.not_deleted(select(Customer.id)), user, session
    )
    ids = list((await session.execute(stmt)).scalars().all())
    return ok(await stage.stage_distribution(session, ids))


@router.post("/customers")
async def create_customer(
    payload: CustomerCreate,
    request: Request,
    user: CurrentUser = Depends(require_permission("customer:create")),
    session: AsyncSession = Depends(get_db),
):
    """新建客户（第八批 8.15：支持请求幂等）。

    弱网重试是真实场景：服务端已经建好了、响应没回到客户端，用户再点一次。
    带同一把 `request_key`（body 字段或 `X-Request-Key` 头）时：
    同键同内容回放第一次的结果、同键不同内容报冲突、同键并发只允许一个成功。
    没带键就照旧创建，但响应里会说明**这次没有幂等保护**。
    """
    data = payload.model_dump()
    contact_data = data.pop("contact", None)
    await settings_service.ensure_dictionary_value(
        session, type="customer_level", code=data.get("level"), field_label="客户等级"
    )
    # 指定其他负责人属于**分配**动作，不是创建动作：只有 customer:create 的用户
    # 不能借新建接口把客户直接挂到任意同事名下。未指定负责人时仍由服务层归创建人，
    # 与前端“不选 = 归自己”的口径一致。
    if data.get("owner_id") is not None:
        ensure_permission(user, "customer:assign")
    request_key = idempotency.request_key_from(request, data.pop("request_key", None))
    # 幂等指纹要把“顺带录入的第一位联系人”也算进去：同一个请求键、只改了联系人，
    # 不能当成同一次创建回放。
    request_payload = {**data, "contact": contact_data} if contact_data else data

    reservation = None
    if request_key:
        reservation = await idempotency.reserve(
            session,
            user_id=user.id,
            action="customer:create",
            request_key=request_key,
            payload=request_payload,
            result_type="customer",
        )
        if reservation.should_replay:
            # 回放前重查**当前**可见性（2026-10-07 修）：这条客户可能已经移交给别人、
            # 或者被软删了。原来直接返回缓存 —— 于是客户早就不是你的了，凭一把旧请求键
            # 照样能把资料读走。
            # 口径：**幂等保护的是"不重复创建"，不是"永久授权"**；失去权限就不给回放，
            # 但也不因此再创建一条新记录（回放失败不等于重新执行）。
            if reservation.replay_id is not None:
                try:
                    await svc.get_visible_customer(session, user, reservation.replay_id)
                except AppError:
                    raise AppError(
                        ErrorCode.DATA_SCOPE_DENIED,
                        "这条记录已不在你的可见范围内（可能已移交或删除），无法回放原结果",
                        403,
                    ) from None
            return ok(
                reservation.replay_payload,
                "这次提交此前已成功创建过，已返回原记录（没有重复创建）",
            )

    try:
        customer = await svc.create_customer(session, user, data)
        await write_audit(
            session,
            operator_id=user.id,
            action="create",
            business_type="customer",
            business_id=customer.id,
            after=svc.serialize_customer(customer),
            ip=client_ip(request),
        )
        if contact_data:
            contact = await create_contact_for_customer(
                session,
                customer_id=customer.id,
                name=contact_data["name"],
                title=contact_data.get("title"),
                department=contact_data.get("department"),
                mobile=contact_data.get("mobile"),
                email=contact_data.get("email"),
                wechat=contact_data.get("wechat"),
                wangwang=contact_data.get("wangwang"),
                alibaba=contact_data.get("alibaba"),
                is_primary=False,
                source="手工录入",
            )
            await write_audit(
                session,
                operator_id=user.id,
                action="create",
                business_type="contact",
                business_id=contact.id,
                after=svc.serialize_contact(contact),
                ip=client_ip(request),
            )
        body = await _serialize_with_followers(session, customer)
        if reservation is not None:
            await idempotency.complete(
                session, reservation, result_payload=body, result_id=customer.id
            )
        await session.commit()
    except Exception:
        # 失败就释放占位：用户改完表单会带同一把键重试，内容必然不同，
        # 不释放会把"改错重填"误判成"同键不同内容"冲突。
        if reservation is not None:
            await idempotency.release(session, reservation)
        raise

    if request_key:
        return ok(body, "客户已创建")
    return ok(body, "客户已创建（本次未带请求键，弱网重试可能产生重复客户）")


@router.get("/customers/{customer_id}")
async def get_customer(
    customer_id: int,
    user: CurrentUser = Depends(require_permission("customer:view")),
    session: AsyncSession = Depends(get_db),
):
    customer = await svc.get_visible_customer(session, user, customer_id)
    counts = await svc.contact_counts(session, [customer.id])
    tag_map = await tag_svc.tags_of_customers(session, [customer.id])
    from app.modules.customer.followers import followers_map

    follower_map = await followers_map(session, [customer.id])
    remark_names = await svc.my_wecom_remark_names(session, user, [customer.id])
    from app.modules.contact_util import can_view_full_contact

    contact_full = await can_view_full_contact(session, user, customer_id=customer.id)
    historical_orders = await stage.historical_order_counts_map(session, [customer.id])
    return ok(
        svc.serialize_customer(
            customer,
            contact_count=counts.get(customer.id, 0),
            historical_order_count=historical_orders.get(customer.id, 0),
            tags=tag_map.get(customer.id, []),
            followers=follower_map.get(customer.id, []),
            display_name=remark_names.get(customer.id),
            contact_full=contact_full,
        )
    )


@router.patch("/customers/{customer_id}")
async def update_customer(
    customer_id: int,
    payload: CustomerUpdate,
    request: Request,
    user: CurrentUser = Depends(require_permission("customer:update")),
    session: AsyncSession = Depends(get_db),
):
    customer = await svc.get_visible_customer(session, user, customer_id, for_update=True)
    before = svc.serialize_customer(customer)
    changes = payload.model_dump(exclude_unset=True)
    # 客户档案上的联系方式同样不许把脱敏星号写回库（个人客户会走到这里）。
    for field in ("phone", "wechat", "wangwang", "email"):
        if field in changes and is_masked_contact_value(field, changes[field]):
            raise AppError(
                ErrorCode.PARAM_ERROR,
                "联系方式显示为星号时不能保存，请让有权限的同事修改",
                422,
            )
    # 主人口径（2026-12-08）：联系方式（手机）、微信号、旺旺名称至少留一项；座机与邮箱不参与。
    # 只在本次确实动了这几项时判，避免历史客户只改备注也被拦；客户可能把
    # 联系方式挂在联系人上，所以还要把现有联系人的手机/座机/微信号/旺旺一起算。
    reachable_fields = ("phone", "wechat", "alibaba_shop", "wangwang")
    if any(field in changes for field in reachable_fields) or "customer_type" in changes:
        final_type = changes.get("customer_type", customer.customer_type)
        if final_type == "个人":
            if not _has_reachable_channel(
                phone=changes.get("phone", customer.phone),
                wechat=changes.get("wechat", customer.wechat),
                wangwang=changes.get("wangwang", customer.wangwang),
                alibaba_shop=changes.get("alibaba_shop", customer.alibaba_shop),
            ):
                raise AppError(ErrorCode.PARAM_ERROR, _REACHABLE_CHANNEL_ERROR, 422)
        else:
            contact_rows = (
                await session.execute(
                    select(Contact.mobile, Contact.wechat, Contact.wangwang, Contact.alibaba).where(
                        Contact.customer_id == customer.id,
                        Contact.deleted_at.is_(None),
                    )
                )
            ).all()
            has_contact_channel = any(
                (value or "").strip()
                for row in contact_rows
                for value in row
            )
            if not has_contact_channel and not _has_reachable_channel(
                phone=changes.get("phone", customer.phone),
                wechat=changes.get("wechat", customer.wechat),
                wangwang=changes.get("wangwang", customer.wangwang),
                alibaba_shop=changes.get("alibaba_shop", customer.alibaba_shop),
            ):
                raise AppError(ErrorCode.PARAM_ERROR, _REACHABLE_CHANNEL_ERROR, 422)
    if "level" in changes:
        await settings_service.ensure_dictionary_value(
            session, type="customer_level", code=changes.get("level"), field_label="客户等级"
        )
    for field, value in changes.items():
        setattr(customer, field, value)
    # 补核历史联系时间（第七批 7.5）：填了真实联系时间就说明"未知"不成立了，
    # 这个客户重新回到自动回收/冷落扫描的视野里。
    #
    # ⚠️ 必须用 `"last_followup_at" in changes` 判断"这个字段被显式传了"，
    # 不能只看值非空（审查 B2-04）。原来的写法在 `{"last_followup_at": null}` 时
    # 整个分支不执行，于是：
    #   · 时间被清成 NULL（`setattr` 是无差别写入），
    #   · 而 `last_contact_unknown` **仍是 False**（"我们知道他什么时候联系的"）。
    # 结果这条客户既没有联系时间、又不被当成"未知"，回收扫描就退回用**建档时间**
    # 当联系时间，把他错误地列进回收候选/预告里 —— 而正确标记为未知的对照客户
    # 会进"待补核"名单，两者待遇相反。
    #
    # 口径：**时间被清空 == 又变成"不知道上次联系是什么时候"**，标记要跟着恢复，
    # 让这条客户回到"待补核"名单，而不是被当成可回收对象。
    if "last_followup_at" in changes:
        customer.last_contact_unknown = changes["last_followup_at"] is None
    await session.flush()
    await write_audit(
        session,
        operator_id=user.id,
        action="update",
        business_type="customer",
        business_id=customer.id,
        before=before,
        after=svc.serialize_customer(customer),
        ip=client_ip(request),
    )
    await session.commit()
    return ok(await _serialize_with_followers(session, customer), "已保存")


@router.delete("/customers/{customer_id}")
async def delete_customer(
    customer_id: int,
    request: Request,
    user: CurrentUser = Depends(
        require_permission("customer:delete", "customer:delete_own")
    ),
    session: AsyncSession = Depends(get_db),
):
    """软删客户（03-API §7、§42.1）。

    权限分两档（2026-11-13 用户确认）：

    - `customer:delete`：数据范围内可删（主管/管理员，沿用原口径）；
    - `customer:delete_own`：只能删**负责人是自己**的客户（业务员）。
      公海客户没有负责人，不在这档里 —— 不能因为"看得见公海"就把它们删了。

    只置 `deleted_at`，名下联系人/商机/报价/订单/跟进一条都不删、也不改挂；
    恢复仍在 `POST /customers/{id}/restore`（与删除同一档：`customer:delete` /
    `customer:delete_own`）。
    """
    customer = await svc.get_visible_customer(session, user, customer_id, for_update=True)
    # 先判"这条能不能删"再取快照/写审计：越权的请求不该留下任何删除痕迹
    await svc.ensure_can_delete_customer(session, user, customer)
    before = svc.serialize_customer(customer)
    cancelled_tasks = await svc.delete_customer(session, customer)
    await write_audit(
        session,
        operator_id=user.id,
        action="delete",
        business_type="customer",
        business_id=customer.id,
        before=before,
        after={"cancelled_task_count": cancelled_tasks},
        ip=client_ip(request),
    )
    await session.commit()
    message = "客户已删除"
    if cancelled_tasks:
        message += f"，{cancelled_tasks} 条未完成待办已取消"
    return ok({"cancelled_task_count": cancelled_tasks}, message)


@router.post("/customers/{customer_id}/restore")
async def restore_customer(
    customer_id: int,
    request: Request,
    user: CurrentUser = Depends(
        require_permission("customer:delete", "customer:delete_own")
    ),
    session: AsyncSession = Depends(get_db),
    payload: CustomerRestore | None = None,
):
    """恢复一个被**直接删除**的客户（03-API §42.2）。

    与删除**共用同一档钥匙**（`customer:delete`）：主管/管理员按数据范围恢复，
    业务员凭 `customer:delete_own` 只能恢复**负责人是自己**的客户（2026-11-13
    用户确认）。恢复按"归属"判，不按"谁删的"判：主管删掉的、负责人仍是本人的
    客户，业务员可以捡回来；公海客户没有负责人，不在这档里。

    **但"顺手改归属"要多一把钥匙**（主人口径 2026-10-08）：传了 `owner_id` 就不再是
    "把客户捡回来"，而是一次**改派**——改派本来就归 `customer:assign` 管，这里跟着要。
    否则只有"删除客户"权限的人能借恢复这个入口把客户交到别人名下，等于绕开了分配权限。
    不传 `owner_id`（归还原负责人）不额外要权限。

    三条硬边界：
    - **被合并掉的客户不给恢复**（400）。它名下已经被搬空，恢复只会得到一个空壳，
      还会把"它已经并进某某了"这个事实盖掉 —— 用户会以为数据丢了。界面上那一类
      本来也只给"去向"链接、不给恢复按钮。
    - **原负责人已停用 / 账号已没**时，返回 `REQUIRED_FIELD_MISSING`(40003) + 422，
      文案是"请指定一位新的负责人"。**调用方认这个错误标识，别去匹配提示文字** ——
      本接口只有这一处会抛 40003（`CustomerRestore` 只有 `owner_id` 一个字段，
      参数校验失败走的是 40001，撞不上）。带上在职的 `owner_id` 再来一次即可。
    - **换了负责人就是把责任一起接过去**（回收站复审第三轮修）：归属历史、未完成待办、
      名下单据、公海/私海标记都在服务层的**同一笔事务**里办完，而且只搬**原负责人**
      名下的 —— 其他在职同事的活、订单的业绩归属一个字不动。
    """
    new_owner_id = payload.owner_id if payload else None
    # 先判权限再取数：没有分配权限的人，连"这个客户存不存在"都不必知道
    if new_owner_id is not None:
        ensure_permission(user, "customer:assign")
    customer = await svc.lock_deleted_customer(session, user, customer_id)
    # 先判"这条能不能恢复"再动数据/写审计：越权的请求不该留下任何恢复痕迹
    await svc.ensure_can_restore_customer(session, user, customer)
    before = svc.serialize_customer(customer)
    # 入参整个可以不传（恢复最常见的情形就是"归还原负责人"），
    # 所以 `payload` 有默认值 —— 不带 body 请求也能恢复，别逼调用方编一个空对象。
    documents = await svc.restore_customer(
        session, user, customer, new_owner_id=new_owner_id
    )
    base = "客户已恢复"
    if new_owner_id is not None:
        base = "客户已恢复，接手人已加入跟进人"
    await write_audit(
        session,
        operator_id=user.id,
        action="restore",
        business_type="customer",
        business_id=customer.id,
        before=before,
        # B13-08：恢复审计同样带单据 ids/数量
        after={
            **svc.serialize_customer(customer),
            "document_transfer": {
                "moved": documents.get("moved", {}),
                "moved_total": documents.get("moved_total", 0),
                "skipped_total": documents.get("skipped_total", 0),
            },
        },
        ip=client_ip(request),
    )
    await session.commit()
    return ok(await _serialize_with_followers(session, customer), _transfer_message(base, documents))


def _transfer_message(base: str, documents: dict) -> str:
    """转移/分配成功后那句话：把"有单据被同事先接走"如实说出来。

    为什么要有：客户转过去之后，名下的单据也会跟着走（`documents.py`）。但如果
    某张单据**恰好在同一瞬间**被别的同事先接走了，它会留在那位同事手里 ——
    这是对的（谁先接的归谁），可操作者看到"客户名下少了一张单据"会莫名其妙。
    所以这里把张数与类别一并讲清楚（主人口径 2026-10-07：要提示，不要静默）。
    """
    skipped = documents.get("skipped_total") or 0
    if not skipped:
        return base
    kinds = "、".join(documents.get("skipped_labels") or [])
    detail = f"（{kinds}）" if kinds else ""
    return f"{base}；有 {skipped} 张单据{detail}因已被其他同事接手，未跟着转"


@router.post("/customers/{customer_id}/transfer")
async def transfer_customer(
    customer_id: int,
    payload: CustomerTransfer,
    request: Request,
    user: CurrentUser = Depends(require_permission("customer:assign")),
    session: AsyncSession = Depends(get_db),
):
    customer = await svc.get_visible_customer(session, user, customer_id, for_update=True)
    before = svc.serialize_customer(customer)
    documents = await svc.transfer_customer(
        session, user, customer, payload.owner_id, payload.reason,
        # 转交 = 替换操作人自己的跟进；指定 from_user_id 可转交别人的
        only_from_owner_id=payload.from_user_id or user.id,
    )
    await session.flush()
    # 「转给某个人」与「放回公海」是两种动作，审计分开记（第六批审查第 1 条）：
    # 事后要能看出这个客户是被谁、从哪个入口放回公海的，而不是笼统一条 transfer。
    to_pool = payload.owner_id is None
    await write_audit(
        session,
        operator_id=user.id,
        action="transfer_to_pool" if to_pool else "transfer",
        business_type="customer",
        business_id=customer.id,
        before=before,
        # B13-08：转移审计带单据 ids/数量，事后能复算"哪些单跟着走了"
        after={
            **svc.serialize_customer(customer),
            "document_transfer": {
                "moved": documents.get("moved", {}),
                "moved_total": documents.get("moved_total", 0),
                "skipped_total": documents.get("skipped_total", 0),
            },
        },
        ip=client_ip(request),
    )
    await session.commit()
    data = await _serialize_with_followers(session, customer)
    # 「哪些单据跟着走了、有没有被同事先接走的」一并回给前端（§并发提示）：
    # 统一客户端只把 `data` 交给页面，所以这项必须放在 data 里，不能只写在 message。
    data["document_transfer"] = documents
    return ok(data, _transfer_message("已放入公海" if to_pool else "已转交", documents))


@router.post("/customers/{customer_id}/followers")
async def add_customer_followers(
    customer_id: int,
    payload: FollowersAdd,
    request: Request,
    user: CurrentUser = Depends(require_permission("customer:assign")),
    session: AsyncSession = Depends(get_db),
):
    """给客户添加跟进人（可一次多个）。默认负责人不变。"""
    from app.modules.customer.followers import add_followers, followers_map
    from app.modules.user.model import User

    customer = await svc.get_visible_customer(session, user, customer_id, for_update=True)
    targets = sorted({int(uid) for uid in payload.user_ids})
    users = (await session.execute(select(User).where(User.id.in_(targets)))).scalars().all()
    by_id = {row.id: row for row in users}
    missing = [uid for uid in targets if uid not in by_id]
    if missing:
        raise AppError(ErrorCode.NOT_FOUND, f"用户 id={missing[0]} 不存在", 404)
    inactive = [row.name for row in users if row.status != "active"]
    if inactive:
        raise AppError(ErrorCode.PARAM_ERROR, f"「{inactive[0]}」已停用，不能作为跟进人", 422)
    before = sorted(await _follower_ids(session, customer.id))
    added = await add_followers(
        session, customer.id, targets, source="manual", created_by=user.id
    )
    after = sorted(await _follower_ids(session, customer.id))
    await write_audit(
        session,
        operator_id=user.id,
        action="add_followers",
        business_type="customer",
        business_id=customer.id,
        before={"follower_ids": before},
        after={"follower_ids": after, "added": added},
        ip=client_ip(request),
    )
    await session.commit()
    follower_map = await followers_map(session, [customer.id])
    data = svc.serialize_customer(
        customer,
        followers=follower_map.get(customer.id, []),
    )
    return ok(data, f"已添加 {len(added)} 位跟进人")


@router.delete("/customers/{customer_id}/followers/{follower_user_id}")
async def remove_customer_follower(
    customer_id: int,
    follower_user_id: int,
    request: Request,
    user: CurrentUser = Depends(require_permission("customer:assign")),
    session: AsyncSession = Depends(get_db),
):
    """移除跟进人；默认负责人不能直接移除（先换默认负责人）。"""
    from app.modules.customer.followers import followers_map, remove_follower

    customer = await svc.get_visible_customer(session, user, customer_id, for_update=True)
    before = sorted(await _follower_ids(session, customer.id))
    removed = await remove_follower(session, customer, follower_user_id)
    if not removed:
        raise AppError(ErrorCode.NOT_FOUND, "该同事不是这个客户的跟进人", 404)
    after = sorted(await _follower_ids(session, customer.id))
    await write_audit(
        session,
        operator_id=user.id,
        action="remove_follower",
        business_type="customer",
        business_id=customer.id,
        before={"follower_ids": before},
        after={"follower_ids": after, "removed": follower_user_id},
        ip=client_ip(request),
    )
    await session.commit()
    follower_map = await followers_map(session, [customer.id])
    data = svc.serialize_customer(
        customer,
        followers=follower_map.get(customer.id, []),
    )
    return ok(data, "已移除跟进人")


async def _follower_ids(session: AsyncSession, customer_id: int) -> list[int]:
    from app.modules.customer.followers import active_follower_ids

    return await active_follower_ids(session, customer_id)


async def _serialize_with_followers(session: AsyncSession, customer) -> dict:
    """客户响应带上有效跟进人（也让兼容别名 owner_* 取到第一位跟进人）。"""
    from app.modules.customer.followers import followers_map

    data = await followers_map(session, [customer.id])
    return svc.serialize_customer(customer, followers=data.get(customer.id, []))


@router.post("/customers/{customer_id}/release-to-pool")
async def release_to_pool(
    customer_id: int,
    request: Request,
    payload: PoolRelease | None = None,
    user: CurrentUser = Depends(require_permission("customer:assign")),
    session: AsyncSession = Depends(get_db),
):
    """把客户放进公海（**人工释放**）。

    履约保护在这里也要拦（返工单 6.3 第 5 条）：客户手上还有在途订单、
    未结应收、有效正式报价或在途打样时，普通操作会被拒，**并说清是哪张单拦住的**。

    主管确需释放时走**例外**：填了 `reason` 就放行，但保护事项与例外决定
    都会记进审计（第 6 条）—— 例外是要有人担责的事。
    判据与定时扫描、回收执行共用同一套 `protection_detail`，不各判一套。

    校验**不在这里做**：`svc.transfer_customer(..., None, ...)` 内部统一拦
    （第六批审查第 1 条）。这样单个转移、分配、批量转移这些同样能把负责人
    清空的入口，走的是同一道关，也不会出现两处各判一套。
    """
    customer = await svc.get_visible_customer(session, user, customer_id, for_update=True)
    reason = (payload.reason if payload else None) or None
    from app.modules.customer.followers import active_follower_ids

    cleared_follower_ids = sorted(await active_follower_ids(session, customer.id))
    # 注意传的是**原始 reason**（可能为空）—— 保护校验靠它判断"到底有没有填原因"。
    # 默认文案交给 default_reason，只用于归属历史，不参与例外判断。
    await svc.transfer_customer(
        session, user, customer, None, reason, default_reason="放入公海"
    )
    await write_audit(
        session,
        operator_id=user.id,
        action="release_to_pool",
        business_type="customer",
        business_id=customer.id,
        after={
            "reason": reason,
            "pool_status": "public",
            # 公海 = 没有跟进人：记下被清空的名单，事后可查
            "cleared_follower_ids": cleared_follower_ids,
        },
        ip=client_ip(request),
    )
    await session.commit()
    return ok(await _serialize_with_followers(session, customer), "已放入公海，跟进人已清空")


@router.post("/customers/{customer_id}/claim")
async def claim_customer(
    customer_id: int,
    request: Request,
    user: CurrentUser = Depends(require_permission("customer:view")),
    session: AsyncSession = Depends(get_db),
):
    """领取公海客户。

    与公海页面的 `POST /public-pool/customers/{id}/claim` 走**同一个服务函数**
    （`svc.claim_customer`）：行锁、可领取条件、幂等、报错文案全部一致。
    此前两处各写一份，检查项已经漂移（公海那边查 pool_status + owner_id，
    这边只查 pool_status）。
    """
    customer, claimed = await svc.claim_customer(session, user, customer_id, reason="公海领取")
    if claimed:
        await write_audit(
            session,
            operator_id=user.id,
            action="claim",
            business_type="customer",
            business_id=customer.id,
            after={"follower_added": user.id},
            ip=client_ip(request),
        )
    await session.commit()
    return ok(
        await _serialize_with_followers(session, customer),
        "领取成功，已加入跟进人" if claimed else f"客户「{customer.name}」已在你的跟进列表",
    )


# ---------------------------------------------------------------- 客户 360

@router.get("/customers/{customer_id}/overview")
async def customer_overview(
    customer_id: int,
    user: CurrentUser = Depends(require_permission("customer:view")),
    session: AsyncSession = Depends(get_db),
):
    """客户 360 概览（03-API §7）。

    前端原先要发 5~6 个请求才能拼出这一屏；这里一次聚合，
    每个板块给"数量 + 最近 5 条"，点进各标签页再拉完整分页。

    2026-10-07（第九批 §9.1）：**逐板块**判对应模块的查看权限与数据范围。
    只要求 `customer:view` 是不够的 —— 有客户查看权、没有 `order:view` 的账号
    （例如财务）此前能从这一个入口拿到订单编号与金额。没权限的板块
    **不查询、不返回**，板块名进 `restricted`，前端据此显示"不可查看"。
    """
    await svc.get_visible_customer(session, user, customer_id)
    return ok(await svc.customer_overview(session, user, customer_id))


@router.get("/customers/{customer_id}/followups")
async def customer_followups(
    customer_id: int,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=200),
    user: CurrentUser = Depends(require_permission("customer:view")),
    session: AsyncSession = Depends(get_db),
):
    """该客户的跟进记录（03-API §7）。

    2026-10-07（第九批 §9.1）：补 `followup:view` 与系统过程记录的来源单据校验。
    此前只要求 `customer:view`、且不判记录归属 —— 有客户查看权的人能看到该客户
    名下**所有人**的跟进内容。现在与 `GET /followups?customer_id=` 同一口径
    （含 `system_source_filter`：系统过程记录仍要看得见来源单据）。
    """
    from app.modules.followup.model import FollowUp
    from app.modules.followup.visibility import system_source_filter

    ensure_permission(user, "followup:view")
    await svc.get_visible_customer(session, user, customer_id)
    stmt = select(FollowUp).where(
        FollowUp.customer_id == customer_id,
        await system_source_filter(session, user),
    )
    rows, total = await paginate(session, stmt.order_by(FollowUp.id.desc()), page, page_size)
    return ok(
        page_data(
            [
                {
                    "id": row.id,
                    "followup_type": row.followup_type,
                    "content": row.content,
                    "customer_feedback": row.customer_feedback,
                    "next_action": row.next_action,
                    "task_due_at": row.planned_at,
                    "exemption_reason": row.exemption_reason,
                    "next_task_id": row.next_task_id,
                    "owner_id": row.owner_id,
                    "created_at": row.created_at,
                }
                for row in rows
            ],
            total,
            page,
            page_size,
        )
    )


@router.get("/customers/{customer_id}/tasks")
async def customer_tasks(
    customer_id: int,
    status: str | None = None,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=200),
    user: CurrentUser = Depends(require_permission("customer:view")),
    session: AsyncSession = Depends(get_db),
):
    """该客户关联的任务（03-API §7）。

    2026-10-07（第九批 §9.1）：补 `task:view` 与任务自己的数据范围 ——
    客户可见不代表客户名下**别人**的任务可见（与任务列表同一口径）。
    """
    from app.modules.task.model import Task

    ensure_permission(user, "task:view")
    await svc.get_visible_customer(session, user, customer_id)
    stmt = select(Task).where(Task.customer_id == customer_id)
    task_scope = await scoped_owner_ids(session, user)
    if task_scope is not None:
        stmt = stmt.where(Task.owner_id.in_(task_scope))
    if status:
        stmt = stmt.where(Task.status == status)
    rows, total = await paginate(session, stmt.order_by(Task.id.desc()), page, page_size)
    return ok(
        page_data(
            [
                {
                    "id": row.id,
                    "title": row.title,
                    "task_type": row.task_type,
                    "status": row.status,
                    "priority": row.priority,
                    "owner_id": row.owner_id,
                    "due_at": row.due_at,
                    "completed_at": row.completed_at,
                }
                for row in rows
            ],
            total,
            page,
            page_size,
        )
    )


@router.get("/customers/{customer_id}/files")
async def customer_files(
    customer_id: int,
    user: CurrentUser = Depends(require_permission("customer:view")),
    session: AsyncSession = Depends(get_db),
):
    """该客户的附件（03-API §7）。

    与 `/business/customer/{id}/files` 等价，这里是文档里的客户子资源写法。
    输出字段与附件面板保持一致，避免前端为同一个东西维护两套解析。
    """
    from app.modules.file.model import BusinessFile, FileRecord
    from app.modules.file.router import is_previewable

    await svc.get_visible_customer(session, user, customer_id)
    rows = (
        await session.execute(
            select(BusinessFile, FileRecord)
            .join(FileRecord, FileRecord.id == BusinessFile.file_id)
            .where(
                BusinessFile.business_type == "customer",
                BusinessFile.business_id == customer_id,
            )
            .order_by(BusinessFile.id.desc())
        )
    ).all()
    return ok(
        [
            {
                "business_file_id": link.id,
                "file_id": stored.id,
                "name": stored.file_name,
                "mime_type": stored.mime_type,
                "size": stored.size,
                "uploaded_by": stored.uploaded_by,
                "created_at": stored.created_at,
                "category": link.category,
                "remark": link.remark,
                # 与附件面板同口径：能在线预览的类型才给预览入口
                "previewable": is_previewable(stored),
            }
            for link, stored in rows
        ]
    )


# ---------------------------------------------------------------- 客户子资源

@router.get("/customers/{customer_id}/opportunities")
async def customer_opportunities(
    customer_id: int,
    status: str | None = None,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=200),
    user: CurrentUser = Depends(require_permission("customer:view")),
    session: AsyncSession = Depends(get_db),
):
    """该客户的商机（03-API §7）。

    与 `GET /opportunities?customer_id=` 等价，这里是客户详情页标签页的写法。
    同样按商机自己的数据范围过滤 —— 客户可见不代表客户名下每条商机都可见。
    第九批 §9.1 补：还要有 `opportunity:view`，否则"有客户权限就能绕过商机模块"。
    """
    from app.modules.opportunity import service as opp_svc

    ensure_permission(user, "opportunity:view")
    await svc.get_visible_customer(session, user, customer_id)
    # 客户可见后，跟进人能看到该客户的全部商机（客户详情页内的历史全貌）
    stmt = opp_svc.build_opportunity_stmt(customer_id=customer_id, status=status)
    rows, total = await paginate(session, stmt, page, page_size)
    stages = await opp_svc.stage_map(session)
    _, owners, counts = await opp_svc.enrichment(session, rows)
    return ok(
        page_data(
            [
                opp_svc.serialize_opportunity(
                    row,
                    stage=stages.get(row.stage_id),
                    customer_name=None,
                    owner_name=owners.get(row.owner_id) if row.owner_id else None,
                    item_count=counts.get(row.id, 0),
                )
                for row in rows
            ],
            total,
            page,
            page_size,
        )
    )


@router.get("/customers/{customer_id}/quotes")
async def customer_quotes(
    customer_id: int,
    status: str | None = None,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=200),
    user: CurrentUser = Depends(require_permission("customer:view")),
    session: AsyncSession = Depends(get_db),
):
    """该客户的报价单（03-API §7）。

    第九批 §9.1：补 `quote:view`（数据范围过滤原本就有，缺的是模块权限本身）。
    """
    from app.modules.quote.model import Quote, QuoteVersion

    ensure_permission(user, "quote:view")
    await svc.get_visible_customer(session, user, customer_id)
    stmt = select(Quote).where(
        Quote.customer_id == customer_id, Quote.deleted_at.is_(None)
    )
    # 客户可见后，跟进人能看到该客户的全部报价（私有草稿仍只对创建人可见）
    stmt = stmt.where(draft_scope(Quote, user.id))
    if status:
        stmt = stmt.where(Quote.status == status)
    rows, total = await paginate(session, stmt.order_by(Quote.id.desc()), page, page_size)

    # 审批状态与金额在**版本**上，不在报价单上（Quote 没有这两列）。
    version_ids = [row.current_version_id for row in rows if row.current_version_id]
    versions: dict[int, QuoteVersion] = {}
    if version_ids:
        found = (
            await session.execute(
                select(QuoteVersion).where(QuoteVersion.id.in_(version_ids))
            )
        ).scalars().all()
        versions = {item.id: item for item in found}

    def version_of(row):
        return versions.get(row.current_version_id) if row.current_version_id else None

    items = []
    for row in rows:
        version = version_of(row)
        items.append(
            {
                "id": row.id,
                "quote_no": row.quote_no,
                "customer_id": row.customer_id,
                "owner_id": row.owner_id,
                "status": row.status,
                "valid_until": row.valid_until,
                "current_version_id": row.current_version_id,
                "current_version_no": version.version_no if version else None,
                "current_version_amount": version.total_amount if version else None,
                "current_version_amount_exact": str(version.total_amount) if version else None,
                # 币种跟着金额一起给（第九批 §9.9）：前端不能假设是人民币。
                # 版本缺失时给 null，由前端提示"币种待核实"。
                "currency": version.currency if version else None,
                "approval_status": version.approval_status if version else None,
                "created_at": row.created_at,
            }
        )
    return ok(page_data(items, total, page, page_size))


@router.get("/customers/{customer_id}/orders")
async def customer_orders(
    customer_id: int,
    status: str | None = None,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=200),
    user: CurrentUser = Depends(require_permission("customer:view")),
    session: AsyncSession = Depends(get_db),
):
    """该客户的销售订单（03-API §7）。

    第九批 §9.1：补 `order:view`（数据范围过滤原本就有，缺的是模块权限本身）。
    """
    from app.modules.order import service as order_svc
    from app.modules.order.model import SalesOrder

    ensure_permission(user, "order:view")
    await svc.get_visible_customer(session, user, customer_id)
    stmt = select(SalesOrder).where(SalesOrder.customer_id == customer_id)
    if status:
        stmt = stmt.where(SalesOrder.status == status)
    rows, total = await paginate(session, stmt.order_by(SalesOrder.id.desc()), page, page_size)
    ctx = await order_svc.order_context(session, rows)
    return ok(
        page_data(
            [
                order_svc.serialize_order(
                    row,
                    customer_name=ctx["customers"].get(row.customer_id),
                    owner_name=ctx["owners"].get(row.owner_id) if row.owner_id else None,
                    received_amount=ctx["received"].get(row.id),
                    item_count=ctx["counts"].get(row.id, 0),
                    return_offset_amount=ctx["return_offsets"].get(row.id, 0),
                )
                for row in rows
            ],
            total,
            page,
            page_size,
        )
    )


@router.post("/customers/{customer_id}/assign")
async def assign_customer(
    customer_id: int,
    payload: CustomerTransfer,
    request: Request,
    user: CurrentUser = Depends(require_permission("customer:assign")),
    session: AsyncSession = Depends(get_db),
):
    """分配客户负责人（03-API §7）。

    与 `POST /customers/{id}/transfer` 是同一件事（同一份 `transfer_customer` 实现），
    区别只是权限点：transfer 是"业务员之间转"，assign 是"主管分配"。
    文档两个都列了，就都留着。
    """
    customer = await svc.get_visible_customer(session, user, customer_id, for_update=True)
    before = svc.serialize_customer(customer)
    documents = await svc.transfer_customer(
        session, user, customer, payload.owner_id, payload.reason,
        # 主管分配默认只把接手人加入跟进人，不替换谁；需要替换时显式给 from_user_id
        only_from_owner_id=payload.from_user_id,
        # 原始 reason 参与保护校验，默认文案只进归属历史
        default_reason="主管分配",
    )
    await session.flush()
    # 同 transfer：owner_id 为空就是「放回公海」，审计动作分开记
    to_pool = payload.owner_id is None
    await write_audit(
        session,
        operator_id=user.id,
        action="assign_to_pool" if to_pool else "assign",
        business_type="customer",
        business_id=customer.id,
        before=before,
        after=svc.serialize_customer(customer),
        ip=client_ip(request),
    )
    await session.commit()
    data = await _serialize_with_followers(session, customer)
    data["document_transfer"] = documents  # 同 transfer：并发的如实交代要回给页面
    return ok(data, _transfer_message("已放入公海" if to_pool else "已分配", documents))


# ---------------------------------------------------------------- 联系人

@router.get("/customers/{customer_id}/contacts")
async def list_contacts(
    customer_id: int,
    user: CurrentUser = Depends(require_permission("customer:view")),
    session: AsyncSession = Depends(get_db),
):
    await svc.get_visible_customer(session, user, customer_id)
    stmt = (
        select(Contact)
        .where(Contact.customer_id == customer_id, Contact.deleted_at.is_(None))
        .order_by(Contact.id.asc())
    )
    rows = (await session.execute(stmt)).scalars().all()
    # 对外响应一律走脱敏版本（第八批 8.2）：是否完整按已确认规则决定，
    # 见 contact_util.can_view_full_contact。审计里仍然保留完整值。
    return ok(await svc.serialize_contacts_masked(session, user, list(rows)))


@router.post("/customers/{customer_id}/contacts")
async def create_contact(
    customer_id: int,
    payload: ContactForCustomerCreate,
    request: Request,
    user: CurrentUser = Depends(require_permission("customer:update")),
    session: AsyncSession = Depends(get_db),
):
    customer = await svc.get_visible_customer(session, user, customer_id)
    if not _has_reachable_channel(
        customer,
        mobile=payload.mobile,
        wechat=payload.wechat,
        wangwang=payload.wangwang,
        alibaba=payload.alibaba,
    ):
        raise AppError(ErrorCode.PARAM_ERROR, _REACHABLE_CHANNEL_ERROR, 422)
    data = payload.model_dump(exclude={"request_key"})
    request_key = idempotency.request_key_from(request, payload.request_key)
    reservation = None
    if request_key:
        reservation = await idempotency.reserve(
            session, user_id=user.id, action="contact:create",
            request_key=request_key, payload={"customer_id": customer_id, **data}, result_type="contact",
        )
        if reservation.should_replay:
            # 联系方式按本次权限脱敏，回放记录只存联系人编号。
            contact = await svc.get_contact_or_404(session, reservation.replay_payload["id"])
            if contact.customer_id != customer_id:
                raise AppError(ErrorCode.NOT_FOUND, "联系人已移出该客户", 404)
            return ok(await svc.serialize_contact_masked(session, user, contact), "联系人已创建，已返回原记录")

    if payload.is_primary:
        # **先腾位再插**：占主位必须排在任何写入之前，否则这次 INSERT 自己就会
        # 撞上那条部分唯一索引（第十批 10.4）。腾位 = 锁客户行 + 取消同客户
        # 其它主联系人的标记。
        await take_primary_slot(session, customer.id)
    contact = Contact(
        **data,
        customer_id=customer.id,
        owner_id=None,
        source="手工录入",
    )
    session.add(contact)
    await session.flush()
    if contact.is_primary:
        await svc.set_primary_contact(session, contact)
    await write_audit(
        session,
        operator_id=user.id,
        action="create",
        business_type="contact",
        business_id=contact.id,
        after=svc.serialize_contact(contact),
        ip=client_ip(request),
    )
    if reservation is not None:
        await idempotency.complete(session, reservation, result_payload={"id": contact.id}, result_id=contact.id)
    await session.commit()
    return ok(await svc.serialize_contact_masked(session, user, contact), "联系人已创建")


@router.patch("/contacts/{contact_id}")
async def update_contact(
    contact_id: int,
    payload: ContactUpdate,
    request: Request,
    user: CurrentUser = Depends(require_permission("customer:update")),
    session: AsyncSession = Depends(get_db),
):
    contact = await svc.get_visible_contact(session, user, contact_id)
    before = svc.serialize_contact(contact)
    if payload.is_primary:
        # 要占主位：先腾位再写库（理由同新建那条接口）。
        # `exclude=自己`：这条联系人可能本来就是主，腾位时别把它一起刷掉。
        await take_primary_slot(session, contact.customer_id, exclude=contact.id)
    fields = payload.model_dump(exclude_unset=True)
    # 主人口径（2026-12-08）：联系方式、微信号、旺旺名称至少留一项。
    # 只在本次确实动了手机/微信号/旺旺时校验，避免把历史上“只录了姓名”的老联系人
    # 因为改个职位就拦住；座机与邮箱可填，但不参与这个口径。
    channel_fields = ("mobile", "wechat", "wangwang", "alibaba")
    if any(field in fields for field in channel_fields):
        parent = await svc.get_visible_customer(session, user, contact.customer_id)
        if not _has_reachable_channel(
            parent,
            mobile=fields.get("mobile", contact.mobile),
            wechat=fields.get("wechat", contact.wechat),
            wangwang=fields.get("wangwang", contact.wangwang),
            alibaba=fields.get("alibaba", contact.alibaba),
        ):
            raise AppError(ErrorCode.PARAM_ERROR, _REACHABLE_CHANNEL_ERROR, 422)
    # 脱敏值不许回写（2026-10-12 第四轮）。
    #
    # 起因：对外响应是按权限脱敏的（`138****8000`），而这条接口的入参从来没挡过
    # 脱敏形状的值。以前前端没有编辑入口，这条路走不到；现在加了编辑，
    # "打开编辑框（号码是星号）→ 只改职位 → 保存"就会把**真实号码覆盖成星号串**，
    # 而且审计里的 before 也已经是个星号，事后查不回来。
    #
    # 所以：收到脱敏形状的值就明确拒绝，并把"为什么"写给用户（不静默忽略 ——
    # 静默忽略等于让人以为改成功了）。要改号码就得有看完整号码的权限。
    for field in ("mobile", "phone", "email", "wechat", "wangwang", "alibaba"):
        if field in fields and is_masked_contact_value(field, fields[field]):
            raise AppError(
                ErrorCode.FORBIDDEN,
                "这条联系人的联系方式对你是脱敏的（显示为星号），不能把星号保存回去。"
                "请让有权限的人修改，或请管理员为你开通「客户联系方式完整查看」权限后重试。",
                403,
            )
    for field, value in fields.items():
        setattr(contact, field, value)
    await session.flush()
    if contact.is_primary:
        await svc.set_primary_contact(session, contact)
    await write_audit(
        session,
        operator_id=user.id,
        action="update",
        business_type="contact",
        business_id=contact.id,
        before=before,
        after=svc.serialize_contact(contact),
        ip=client_ip(request),
    )
    await session.commit()
    return ok(await svc.serialize_contact_masked(session, user, contact), "已保存")


@router.delete("/contacts/{contact_id}")
async def delete_contact(
    contact_id: int,
    request: Request,
    user: CurrentUser = Depends(require_permission("customer:update")),
    session: AsyncSession = Depends(get_db),
):
    from datetime import UTC, datetime

    contact = await svc.get_visible_contact(session, user, contact_id)
    before = svc.serialize_contact(contact)
    contact.deleted_at = datetime.now(UTC)
    await write_audit(
        session,
        operator_id=user.id,
        action="delete",
        business_type="contact",
        business_id=contact.id,
        before=before,
        ip=client_ip(request),
    )
    await session.commit()
    return ok(None, "联系人已删除")


# ------------------------------------------- 03-API §8 的 RESTful 联系人接口
#
# 现有实现是嵌套在客户下的（`/customers/{id}/contacts`），前端一直用那套。
# 这里补文档要求的扁平写法，内部复用同一份查询与校验：
# 两套路径同一份实现，不会出现"从哪个入口进来行为不一样"。


@router.get("/contacts")
async def list_all_contacts(
    keyword: str | None = None,
    customer_id: int | None = None,
    owner_id: int | None = None,
    only_primary: bool = False,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=200),
    user: CurrentUser = Depends(require_permission("customer:view")),
    session: AsyncSession = Depends(get_db),
):
    """联系人总列表（03-API §8）。

    与客户详情里的联系人列表共用数据范围规则：只能看到自己范围内的
    客户的联系人，否则会从联系人这条路绕过客户的数据权限。
    """
    stmt = select(Contact).where(Contact.deleted_at.is_(None))
    if customer_id:
        stmt = stmt.where(Contact.customer_id == customer_id)
    if owner_id:
        stmt = stmt.where(Contact.owner_id == owner_id)
    if only_primary:
        stmt = stmt.where(Contact.is_primary.is_(True))
    if keyword:
        like = f"%{keyword.strip()}%"
        stmt = stmt.where(
            or_(Contact.name.ilike(like), Contact.mobile.ilike(like), Contact.email.ilike(like))
        )

    # 数据范围：按联系人所属客户过滤（多跟进人：任一跟进人在范围内即可）
    owner_ids = await scoped_owner_ids(session, user)
    if owner_ids is not None:
        from app.modules.customer.visibility import customer_scope_clause_from

        allowed = select(Customer.id).where(
            Customer.deleted_at.is_(None), customer_scope_clause_from(owner_ids)
        )
        stmt = stmt.where(or_(Contact.customer_id.in_(allowed), Contact.customer_id.is_(None)))

    rows, total = await paginate(session, stmt.order_by(Contact.id.desc()), page, page_size)
    return ok(
        page_data(
            await svc.serialize_contacts_masked(session, user, list(rows)),
            total,
            page,
            page_size,
        )
    )


@router.get("/contacts/{contact_id}")
async def get_contact(
    contact_id: int,
    user: CurrentUser = Depends(require_permission("customer:view")),
    session: AsyncSession = Depends(get_db),
):
    contact = await svc.get_visible_contact(session, user, contact_id)
    return ok(await svc.serialize_contact_masked(session, user, contact))


@router.post("/contacts")
async def create_standalone_contact(
    payload: ContactStandaloneCreate,
    request: Request,
    user: CurrentUser = Depends(require_permission("customer:update")),
    session: AsyncSession = Depends(get_db),
):
    """新建联系人（03-API §8）。

    与嵌套写法共用 `svc.create_contact_for_customer`，
    所以"第一个联系人自动设为主联系人"这条规则两处一致。
    """
    customer = await svc.get_visible_customer(session, user, payload.customer_id)
    if not _has_reachable_channel(
        customer,
        mobile=payload.mobile,
        wechat=payload.wechat,
        wangwang=payload.wangwang,
        alibaba=payload.alibaba,
    ):
        raise AppError(ErrorCode.PARAM_ERROR, _REACHABLE_CHANNEL_ERROR, 422)
    data = payload.model_dump(exclude={"customer_id"})
    contact = await create_contact_for_customer(
        session,
        customer_id=customer.id,
        name=data.pop("name"),
        mobile=data.get("mobile"),
        email=data.get("email"),
        owner_id=None,
        source="手工录入",
        is_primary=data.get("is_primary"),
    )
    # 其余可选字段（职位/部门/微信等）按入参补上
    for field, value in data.items():
        if value is not None and hasattr(contact, field):
            setattr(contact, field, value)
    await session.flush()
    await write_audit(
        session,
        operator_id=user.id,
        action="create",
        business_type="contact",
        business_id=contact.id,
        after=svc.serialize_contact(contact),
        ip=client_ip(request),
    )
    await session.commit()
    return ok(await svc.serialize_contact_masked(session, user, contact), "联系人已创建")


@router.post("/contacts/{contact_id}/set-primary")
async def set_primary_contact(
    contact_id: int,
    request: Request,
    user: CurrentUser = Depends(require_permission("customer:update")),
    session: AsyncSession = Depends(get_db),
):
    """把某个联系人设为主联系人（03-API §8）。

    同一客户下同时只能有一个主联系人 —— `set_primary_contact` 会把
    其余联系人取消主标记，这里不重复实现该规则。
    """
    contact = await svc.get_visible_contact(session, user, contact_id)
    if contact.customer_id is None:
        raise AppError(ErrorCode.PARAM_ERROR, "该联系人还没有关联客户，不能设为主联系人", 422)
    await svc.set_primary_contact(session, contact)
    await session.flush()
    await write_audit(
        session,
        operator_id=user.id,
        action="set_primary",
        business_type="contact",
        business_id=contact.id,
        after={"customer_id": contact.customer_id},
        ip=client_ip(request),
    )
    await session.commit()
    return ok(
        await svc.serialize_contact_masked(session, user, contact), "已设为主联系人"
    )


@router.post("/contacts/{contact_id}/bind-customer")
async def bind_contact_customer(
    contact_id: int,
    payload: ContactBindCustomer,
    request: Request,
    user: CurrentUser = Depends(require_permission("customer:update")),
    session: AsyncSession = Depends(get_db),
):
    """把联系人关联到客户（03-API §8）。

    与 `/contacts/{id}/change-customer` 的区别：这个用在校验阶段
    （联系人还没有客户，或要给一个错挂的联系人纠正归属），
    语义上是"绑定"，所以允许从"无客户"绑到"有客户"。
    """
    contact = await svc.get_visible_contact(session, user, contact_id)
    customer = await svc.get_visible_customer(session, user, payload.customer_id)
    #: 改挂（本来挂在别的客户上）与首次绑定要说不同的话 —— 见下面的返回文案
    previous_customer_id = contact.customer_id
    # 改挂统一走这一条路径：先锁两个客户、腾出目标客户的主位，**最后**才写归属。
    # 顺序反过来会在"腾位"那次查询上触发 autoflush，把"已挂新客户、还带着主标记"
    # 的这条先写下去，撞唯一索引报 500（第十批 10.4 复审）。
    before = await svc.move_contact_to_customer(
        session, contact, customer, user=user, is_primary=payload.is_primary
    )
    await write_audit(
        session,
        operator_id=user.id,
        action="bind_customer",
        business_type="contact",
        business_id=contact.id,
        before=before,
        after=svc.serialize_contact(contact),
        ip=client_ip(request),
    )
    await session.commit()
    # 返回文案要把**历史去向**说清楚（主人 2026-10-12 定的口径：联系人跳槽、录错了
    # 要纠正都是真事，所以跨客户改挂**合法、不拦**；但必须讲明白一件事）：
    #
    # **跟进记录挂的是客户，不是联系人** —— `followups.customer_id` 记的是当时
    # 沟通的那一家，客户详情页也是按 `customer_id` 查跟进的。所以联系人改挂之后，
    # 他过去在**原来那家**名下的跟进/沟通记录仍然留在原客户那里，不会跟过来。
    # 不说清楚的话，改挂的人会以为"历史一起搬走了"，回头在新客户页上找不到，
    # 只会怀疑系统把数据弄丢了。
    is_rebound = bool(previous_customer_id) and previous_customer_id != customer.id
    payload_out = await svc.serialize_contact_masked(session, user, contact)
    if is_rebound:
        # FollowUp 在本文件里是**函数内局部导入**的（见跟进列表那处），这里照做，
        # 免得在模块顶部多引一个模块级依赖
        from sqlalchemy import func

        from app.modules.followup.model import FollowUp

        # 留几条跟进在原来那家？—— 给出**真实条数**，别只说"有些记录"
        stayed = await session.scalar(
            select(func.count()).select_from(FollowUp).where(
                FollowUp.customer_id == previous_customer_id,
                FollowUp.contact_id == contact.id,
            )
        )
        message = (
            f"已把联系人「{contact.name}」改挂到客户「{customer.name}」。"
            f"注意：他过去在原来那家的 {int(stayed or 0)} 条跟进记录仍留在原客户那里"
            "（跟进是挂在客户上的，不会跟着联系人走）；需要留痕的话，请在新客户下补一条说明。"
        )
        # ⚠️ `message` 前端**收不到**（`client.ts` 的成功分支只返回 `body.data`），
        # 所以关键信息必须同时放进 data 里，界面才能照着提示。
        payload_out = {
            **payload_out,
            'rebound_from_customer_id': previous_customer_id,
            'stayed_followup_count': int(stayed or 0),
        }
    else:
        message = f"已关联到客户「{customer.name}」"
    return ok(payload_out, message)


@router.post("/contacts/{contact_id}/change-customer")
async def change_contact_customer(
    contact_id: int,
    payload: ContactBindCustomer,
    request: Request,
    user: CurrentUser = Depends(require_permission("customer:update")),
    session: AsyncSession = Depends(get_db),
):
    """把联系人改挂到另一个客户（03-API §8）。

    与 bind 的区别是这里要求**原本就有客户**：改挂是纠正性操作，
    如果原本没有客户，那是 bind 的场景，走错接口容易把"新建联系人时忘挂客户"
    当成一次改挂记录进审计。
    """
    contact = await svc.get_visible_contact(session, user, contact_id)
    if contact.customer_id is None:
        raise AppError(
            ErrorCode.PARAM_ERROR, "该联系人还没有关联客户，请用 bind-customer", 422
        )
    if contact.customer_id == payload.customer_id:
        raise AppError(ErrorCode.PARAM_ERROR, "联系人已经属于该客户", 422)
    customer = await svc.get_visible_customer(session, user, payload.customer_id)
    # 同 bind：共用同一条改挂路径（锁客户 → 腾位 → 写归属），见 move_contact_to_customer。
    before = await svc.move_contact_to_customer(
        session, contact, customer, user=user, is_primary=payload.is_primary
    )
    await write_audit(
        session,
        operator_id=user.id,
        action="change_customer",
        business_type="contact",
        business_id=contact.id,
        before=before,
        after=svc.serialize_contact(contact),
        ip=client_ip(request),
    )
    await session.commit()
    return ok(
        await svc.serialize_contact_masked(session, user, contact),
        f"已改挂到客户「{customer.name}」",
    )
