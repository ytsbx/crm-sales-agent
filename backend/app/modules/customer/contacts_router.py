"""联系人专属子资源接口（对齐 03-API §8）。

单独一个 router 是因为路由顺序：`/contacts/{id}/...` 这种"动态段 + 子路径"
必须注册在 `/contacts/{contact_id}` 之前，否则会被后者抢先匹配成一个 id 解析失败。
（同一个坑在 `/customers/export` 上踩过两次，见 main.py 的注释。）

## 与企微的关系

`GET /contacts/{id}/wecom` 是"这个 CRM 联系人对应哪个企微外部联系人"。
绑定关系存在 `wecom_external_contacts.crm_contact_id` 上，
是企微同步模块写入的；读接口不产生任何同步副作用。
唯一的写路径是 `POST /contacts/{id}/wecom/refresh`：只按需刷新这一条联系人的
跟进人与备注，不跑全量同步（2026-12-04）。
"""

from fastapi import APIRouter, Depends, Query
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.deps import CurrentUser, ensure_permission, require_permission
from app.core.errors import AppError, ErrorCode
from app.core.response import ok, page_data, paginate
from app.modules.contact_util import find_duplicate_contacts
from app.modules.customer import service as svc

router = APIRouter(tags=["Customer"])


# ---------------------------------------------------------------- 联系人查重

@router.post("/contacts/deduplicate")
async def deduplicate_contacts(
    payload: dict,
    user: CurrentUser = Depends(require_permission("customer:view")),
    session: AsyncSession = Depends(get_db),
):
    """联系人查重（PRD §5.4 线索转化第 2 步）。

    线索转客户时要先判断"这个联系人是不是已经存在"，
    否则同一个人会被建两遍，跟进记录散在两处。

    可传已有联系人 id（编辑场景），也可传待建字段（新建场景）。
    """
    contact_id = payload.get("contact_id")
    fields = {
        "name": payload.get("name"),
        "mobile": payload.get("mobile"),
        "email": payload.get("email"),
    }
    exclude_id = None

    if contact_id:
        existing = await svc.get_visible_contact(session, user, contact_id)
        exclude_id = existing.id
        # 用库里已有值补全未传的字段；显式传的以后者为准
        fields = {
            "name": fields["name"] or existing.name,
            "mobile": fields["mobile"] or existing.mobile,
            "email": fields["email"] or existing.email,
        }

    if not any(fields.values()):
        raise AppError(
            ErrorCode.REQUIRED_FIELD_MISSING,
            "至少要提供姓名、手机号、邮箱中的一项才能查重",
        )

    matches = await find_duplicate_contacts(session, user=user, **fields)
    if exclude_id is not None:
        matches = [m for m in matches if m.get("id") != exclude_id]
    return ok({"matches": matches, "count": len(matches)})


# ---------------------------------------------------------------- 单个联系人

@router.get("/contacts/{contact_id}/followups")
async def contact_followups(
    contact_id: int,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=200),
    user: CurrentUser = Depends(require_permission("customer:view")),
    session: AsyncSession = Depends(get_db),
):
    """该联系人的跟进记录（03-API §8）。

    跟进记录本身只挂在客户/线索上，但有相当一部分记录了 `contact_id`
    （"跟王经理通了电话"），按联系人看才有意义。
    """
    from app.modules.followup.model import FollowUp
    from app.modules.followup.visibility import followup_visibility_filter

    ensure_permission(user, "followup:view")

    await svc.get_visible_contact(session, user, contact_id)
    stmt = (
        select(FollowUp)
        .where(FollowUp.contact_id == contact_id, await followup_visibility_filter(session, user))
        .order_by(FollowUp.id.desc())
    )
    rows, total = await paginate(session, stmt, page, page_size)
    return ok(
        page_data(
            [
                {
                    "id": row.id,
                    "customer_id": row.customer_id,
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


@router.get("/contacts/{contact_id}/wecom")
async def contact_wecom(
    contact_id: int,
    user: CurrentUser = Depends(require_permission("customer:view")),
    session: AsyncSession = Depends(get_db),
):
    """该联系人对应的企微外部联系人（03-API §8）。

    没绑定过就返回 `bound: false`，而不是 404 —— "没绑定"是正常状态，
    前端据此显示"去企微归一"的入口。企微未配置也不影响这个查询。
    """
    from app.modules.wecom.model import WeComExternalContact, WeComFollowRelationship

    await svc.get_visible_contact(session, user, contact_id)

    externals = (
        await session.execute(
            select(WeComExternalContact)
            .where(WeComExternalContact.crm_contact_id == contact_id)
            .order_by(WeComExternalContact.id.desc())
        )
    ).scalars().all()

    if not externals:
        return ok({"bound": False, "contact_id": contact_id, "externals": []})

    # 每个外部联系人带上"谁加的、什么时候加的"
    # 备注按“本人可见、共享才可见”过滤：这里以前把所有人的 remark 原样返回，
    # 等于绕过企微的备注私密性（2026-12-03 主人确认）。
    external_ids = [item.id for item in externals]
    relations = (
        await session.execute(
            select(WeComFollowRelationship).where(
                WeComFollowRelationship.external_contact_id.in_(external_ids)
            )
        )
    ).scalars().all()
    from app.modules.user.model import User

    me_wecom = (
        await session.execute(select(User.wecom_userid).where(User.id == user.id))
    ).scalar_one_or_none()
    owner_ids = {relation.wecom_userid for relation in relations}
    owner_names = {
        wecom_userid: name
        for wecom_userid, name in (
            await session.execute(
                select(User.wecom_userid, User.name).where(User.wecom_userid.in_(owner_ids))
            )
        ).all()
    }
    from app.modules.wecom.model import WeComUser

    owner_names.update(
        {
            wecom_userid: name
            for wecom_userid, name in (
                await session.execute(
                    select(WeComUser.wecom_userid, WeComUser.name).where(
                        WeComUser.wecom_userid.in_(owner_ids)
                    )
                )
            ).all()
        }
    )
    by_external: dict[int, list[dict]] = {}
    for relation in relations:
        mine = bool(me_wecom) and relation.wecom_userid == me_wecom
        visible = mine or relation.remark_shared
        by_external.setdefault(relation.external_contact_id, []).append(
            {
                "wecom_userid": relation.wecom_userid,
                "owner_name": owner_names.get(relation.wecom_userid),
                "add_time": relation.add_time,
                "add_way": relation.add_way,
                "remark": relation.remark if visible else None,
                "mine": mine,
                "shared": bool(relation.remark_shared),
                "has_remark": bool((relation.remark or "").strip()),
                "status": relation.status,
            }
        )

    return ok(
        {
            "bound": True,
            "contact_id": contact_id,
            "externals": [
                {
                    "id": item.id,
                    "external_userid": item.external_userid,
                    "name": item.name,
                    "type": item.type,
                    "corp_name": item.corp_name,
                    "crm_customer_id": item.crm_customer_id,
                    "normalize_status": item.normalize_status,
                    "last_sync_at": item.last_sync_at,
                    "followers": by_external.get(item.id, []),
                }
                for item in externals
            ],
        }
    )


@router.patch("/contacts/{contact_id}/wecom/remark-sharing")
async def set_wecom_remark_sharing(
    contact_id: int,
    payload: dict,
    user: CurrentUser = Depends(require_permission("customer:view")),
    session: AsyncSession = Depends(get_db),
):
    """把自己的企微备注共享给同客户的跟进人，或取消共享。

    只能改**自己**那条跟进关系：别人的备注在 CRM 里连看都看不到，
    更不能替别人决定共享。企微侧没有对应接口，这个开关只在 CRM 内生效。
    """
    from app.modules.user.model import User
    from app.modules.wecom.model import WeComExternalContact, WeComFollowRelationship

    await svc.get_visible_contact(session, user, contact_id)
    shared = payload.get("shared")
    if not isinstance(shared, bool):
        raise AppError(ErrorCode.PARAM_ERROR, "shared 必须是布尔值", 422)

    me_wecom = (
        await session.execute(select(User.wecom_userid).where(User.id == user.id))
    ).scalar_one_or_none()
    if not me_wecom:
        raise AppError(ErrorCode.PARAM_ERROR, "当前账号还没有绑定企业微信身份", 422)

    relation = (
        await session.execute(
            select(WeComFollowRelationship)
            .join(
                WeComExternalContact,
                WeComExternalContact.id == WeComFollowRelationship.external_contact_id,
            )
            .where(
                WeComExternalContact.crm_contact_id == contact_id,
                WeComFollowRelationship.wecom_userid == me_wecom,
                WeComFollowRelationship.status == "active",
            )
        )
    ).scalars().first()
    if relation is None:
        raise AppError(ErrorCode.NOT_FOUND, "这个联系人没有你的企微跟进关系", 404)

    relation.remark_shared = shared
    await session.commit()
    return ok({"contact_id": contact_id, "shared": shared})


@router.get("/customers/{customer_id}/wecom-remarks")
async def customer_wecom_remarks(
    customer_id: int,
    user: CurrentUser = Depends(require_permission("customer:view")),
    session: AsyncSession = Depends(get_db),
):
    """这家客户直接关联的企微好友及其备注。

    2026-12-08：个人客户没有 CRM 联系人名片，备注挂在企微外部联系人上，
    原来只从联系人表取，于是「我给千漪写的备注」在客户详情里看不到。
    这里补一条按客户取的路，可见性口径和联系人那边完全一致。
    """
    await svc.get_visible_customer(session, user, customer_id)
    return ok(await svc.customer_wecom_remarks(session, user, customer_id))


@router.post("/wecom-contacts/{external_contact_id}/refresh")
async def refresh_wecom_contact_direct(
    external_contact_id: int,
    user: CurrentUser = Depends(require_permission("customer:update")),
    session: AsyncSession = Depends(get_db),
):
    """按**企微外部联系人**刷新备注（个人客户走这条）。

    个人客户没有 CRM 联系人名片，走不了 `/contacts/{id}/wecom/refresh`。
    这里按客户数据范围校验后，直接刷这一条企微好友。
    """
    from app.modules.wecom import service as wecom_svc
    from app.modules.wecom import client as wecom_client
    from app.modules.wecom.model import WeComExternalContact

    external = await session.get(WeComExternalContact, external_contact_id)
    if external is None or external.crm_customer_id is None:
        raise AppError(ErrorCode.NOT_FOUND, "这个企微好友还没有关联客户", 404)
    await svc.get_visible_customer(session, user, external.crm_customer_id)
    try:
        result = await wecom_svc.refresh_contact_follows(
            session, external_contact_id=external.id
        )
    except Exception as error:
        raise AppError(
            ErrorCode.WECOM_SYNC_FAILED,
            f"企微拉取失败：{wecom_client.safe_error_text(error)[:100]}",
            502,
        )
    return ok(result)


@router.post("/contacts/{contact_id}/wecom/refresh")
async def refresh_contact_wecom(
    contact_id: int,
    user: CurrentUser = Depends(require_permission("customer:update")),
    session: AsyncSession = Depends(get_db),
):
    """只刷新**这一个**联系人的企微跟进人与备注，不用跑全量同步。

    为什么单独开一个（2026-12-04 主人反馈）：全量「同步跟进关系」要逐条调
    5,000 多次企微接口，只为了看某个客户刚改的备注，等 80 秒不划算。
    这里对这条联系人的 `external_userid` 调一次 `externalcontact/get`。
    """
    from app.modules.wecom import service as wecom_svc
    from app.modules.wecom import client as wecom_client
    from app.modules.wecom.model import WeComExternalContact

    await svc.get_visible_contact(session, user, contact_id)
    external = (
        await session.execute(
            select(WeComExternalContact)
            .where(WeComExternalContact.crm_contact_id == contact_id)
            .order_by(WeComExternalContact.id.desc())
        )
    ).scalars().first()
    if external is None:
        raise AppError(ErrorCode.NOT_FOUND, "这个联系人还没有绑定企业微信", 404)

    try:
        result = await wecom_svc.refresh_contact_follows(
            session, external_contact_id=external.id
        )
    except Exception as error:  # 企微侧失败要原样告诉用户，不能假装刷新成功
        raise AppError(
            ErrorCode.WECOM_SYNC_FAILED,
            f"企微拉取失败：{wecom_client.safe_error_text(error)[:100]}",
            502,
        )
    return ok(result)
