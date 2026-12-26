"""企微待确认联系人的「按公司分组」视图与整组动作。

单条关联/建档仍然走 `service.bind_customer` / `service.create_customer_from_contact`。
本模块只解决企业联系人被「公司简称/疑似重名」扣住时，一条一条点开核对不可用的问题：

- 只把**公司身份待确认**的企微联系人聚合，个人微信和缺跟进人的记录不混进来；
- 一组一次关联已有客户或建一个新客户，整组联系人一起落在同一客户下；
- 组内联系人必须属于同一个公司标识，前端传的 `company_key` 会再校验一次，
  防止把两家公司误操作成一家。
"""

from collections import Counter
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.deps import CurrentUser
from app.core.errors import AppError, ErrorCode
from app.core.similarity import normalize_name_text
from app.modules.contact_util import create_contact_for_customer
from app.modules.customer import service as customer_service
from app.modules.user.model import User
from app.modules.wecom.model import WeComExternalContact, WeComFollowRelationship, WeComUser

#: 只有这些原因才适合按公司整组处理。其它原因（没有跟进人、客户在公海、
#: 个人同名）各自有独立的处理口径，不能靠「整组建档」绕过。
COMPANY_REVIEW_REASONS = {
    "只有公司简称，需确认公司全称",
    "只有公司简称且存在同名记录，需人工确认",
    "公司名称疑似重复，需人工确认",
    "存在多条同名客户，需人工确认",
    "存在同名但不可用的客户，需人工确认",
}

#: 一组最多一次处理多少联系人。正常企微公司组远小于这个数；上限只是防误传。
MAX_GROUP_CONTACTS = 100


def _name(value: Any) -> str:
    return str(value or "").strip()


def _company(row: WeComExternalContact) -> tuple[str, str, str] | None:
    """返回 (展示名, 公司简称, 全称)；没有公司标识返回 None。"""
    raw = row.raw_data if isinstance(row.raw_data, dict) else {}
    full = _name(raw.get("corp_full_name"))
    short = _name(row.corp_name)
    if (full or short) in ("", "未命名企业"):
        return None
    label = full or short
    return label, short, full


def _company_key(label: str) -> str:
    """公司标识的稳定键：全半角/空格/标点归一后比较。"""
    normalized = normalize_name_text(label).strip().casefold()
    return normalized or label.strip().casefold()


async def _follower_index(
    session: AsyncSession, contact_ids: list[int]
) -> dict[int, list[dict]]:
    """按联系人取企微跟进员工，尽量显示通讯录姓名，不要求已开通 CRM。"""
    if not contact_ids:
        return {}
    follows = (
        await session.execute(
            select(WeComFollowRelationship).where(
                WeComFollowRelationship.external_contact_id.in_(contact_ids)
            )
        )
    ).scalars().all()
    follower_ids = {item.wecom_userid for item in follows}
    names: dict[str, str] = {}
    crm_accounts: dict[str, tuple[int, str | None]] = {}
    if follower_ids:
        crm_rows = (
            await session.execute(
                select(User.wecom_userid, User.id, User.name).where(
                    User.wecom_userid.in_(follower_ids)
                )
            )
        ).all()
        crm_accounts.update({uid: (user_id, name) for uid, user_id, name in crm_rows})
        names.update(
            {uid: name.strip() for uid, _user_id, name in crm_rows if name and name.strip()}
        )
        directory_names = (
            await session.execute(
                select(WeComUser.wecom_userid, WeComUser.name).where(
                    WeComUser.wecom_userid.in_(follower_ids)
                )
            )
        ).all()
        names.update(
            {uid: name.strip() for uid, name in directory_names if name and name.strip()}
        )

    index: dict[int, list[dict]] = {}
    for item in follows:
        account = crm_accounts.get(item.wecom_userid)
        index.setdefault(item.external_contact_id, []).append(
            {
                "wecom_userid": item.wecom_userid,
                "name": names.get(item.wecom_userid),
                "crm_user_id": account[0] if account else None,
                "crm_user_name": account[1] if account else None,
                "add_time": item.add_time,
                "add_way": item.add_way,
                "status": item.status,
            }
        )
    return index


async def company_groups(
    session: AsyncSession,
    *,
    keyword: str | None,
    hold_reason: str | None,
    page: int,
    page_size: int,
    exceptions_only: bool = False,
) -> tuple[list[dict], int]:
    """异常好友按公司聚合。客户查重只适用于旧建档流程。"""
    if exceptions_only:
        from .lead_import import lead_hold_details
        hold_reasons = await lead_hold_details(session)
        hold_peers = {}
    else:
        from .customer_import import import_hold_details
        hold_reasons, hold_peers = await import_hold_details(session)
    if not hold_reasons:
        return [], 0
    # 无公司字段的个人好友无法入组，不必将整份企微资料载入内存。
    c = WeComExternalContact
    rows = await session.execute(
        select(c.id, c.external_userid, c.name, c.avatar, c.type, c.last_sync_at, c.corp_name, c.raw_data)
        .where(
            c.normalize_status == "pending",
            or_(c.corp_name != "", c.raw_data["corp_full_name"].as_string().is_not(None)),
        )
        .order_by(c.id.desc())
    )

    term = _name(keyword).casefold()
    buckets: dict[str, dict] = {}
    for row in rows:
        reason = hold_reasons.get(row.id)
        if not reason or (not exceptions_only and reason not in COMPANY_REVIEW_REASONS):
            continue
        if hold_reason and reason != hold_reason:
            continue
        company = _company(row)
        if company is None:
            continue
        label, short, full = company
        haystack = " ".join(
            part for part in (row.name, short, full, label) if part
        ).casefold()
        if term and term not in haystack:
            continue
        key = _company_key(label)
        bucket = buckets.setdefault(
            key,
            {
                "key": key,
                "label": label,
                "short_name": short or None,
                "full_name": full or None,
                "contacts": [],
                "reasons": Counter(),
            },
        )
        # 同一组里个别联系人可能同时命中了别的公司规则；保留主原因，但把
        # 组内原因合起来展示，避免用户以为整组都只有一种问题。
        bucket["contacts"].append(row)
        bucket["reasons"][reason] += 1

    groups = list(buckets.values())
    groups.sort(key=lambda item: (-len(item["contacts"]), item["label"]))
    total = len(groups)
    start = (page - 1) * page_size
    page_groups = groups[start : start + page_size]
    all_contacts = [row for group in page_groups for row in group["contacts"]]
    followers = await _follower_index(session, [row.id for row in all_contacts])

    items = []
    for group in page_groups:
        contacts = []
        follower_names: list[str] = []
        seen_followers: set[str] = set()
        for row in group["contacts"]:
            row_followers = followers.get(row.id, [])
            for follower in row_followers:
                if follower["status"] != "active":
                    continue
                key = follower.get("crm_user_id") or follower.get("wecom_userid")
                if key and key not in seen_followers:
                    seen_followers.add(key)
                    if follower.get("name"):
                        follower_names.append(follower["name"])
            contacts.append(
                {
                    "id": row.id,
                    "external_userid": row.external_userid,
                    "name": row.name,
                    "avatar": row.avatar,
                    "type": row.type,
                    "last_sync_at": row.last_sync_at,
                    "followers": row_followers,
                    "import_hold_reason": hold_reasons.get(row.id),
                    "import_hold_peers": hold_peers.get(row.id, []),
                }
            )
        reason_counts = group["reasons"]
        primary_reason = reason_counts.most_common(1)[0][0]
        items.append(
            {
                "key": group["key"],
                "label": group["label"],
                "short_name": group["short_name"],
                "full_name": group["full_name"],
                "contact_count": len(contacts),
                "hold_reason": primary_reason,
                "hold_reasons": list(reason_counts.keys()),
                "follower_names": follower_names,
                "contacts": contacts,
            }
        )
    return items, total


async def _locked_contacts(
    session: AsyncSession, contact_ids: list[int], company_key: str
) -> list[WeComExternalContact]:
    """锁住整组联系人并校验：仍是待处理、没有归一过、确实属于同一公司。"""
    ids = sorted({int(contact_id) for contact_id in contact_ids})
    if not ids:
        raise AppError(ErrorCode.PARAM_ERROR, "请选择至少一位联系人", 422)
    if len(ids) > MAX_GROUP_CONTACTS:
        raise AppError(
            ErrorCode.PARAM_ERROR,
            f"一次最多处理 {MAX_GROUP_CONTACTS} 位联系人，请分组操作",
            422,
        )
    rows = (
        await session.execute(
            select(WeComExternalContact)
            .where(WeComExternalContact.id.in_(ids))
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalars().all()
    if len(rows) != len(ids):
        raise AppError(ErrorCode.NOT_FOUND, "有联系人不存在或已被处理，请刷新后重试", 404)
    for row in rows:
        if row.normalize_status != "pending" or row.crm_contact_id or row.crm_customer_id:
            raise AppError(
                ErrorCode.VERSION_CONFLICT,
                "有联系人已经处理过，请刷新后重新确认这一组",
                409,
            )
        company = _company(row)
        if company is None or _company_key(company[0]) != _company_key(company_key):
            raise AppError(
                ErrorCode.PARAM_ERROR,
                "这一组里混入了不同公司的联系人，请拆开分别处理",
                422,
            )
    return rows


async def batch_bind_customer(
    session: AsyncSession,
    *,
    user: CurrentUser,
    contact_ids: list[int],
    customer_id: int,
    company_key: str,
) -> dict:
    """整组关联到同一个已有客户。"""
    customer = await customer_service.get_visible_customer(
        session, user, customer_id, for_update=True
    )
    rows = await _locked_contacts(session, contact_ids, company_key)
    for row in rows:
        contact = await create_contact_for_customer(
            session,
            customer_id=customer.id,
            name=row.name or row.external_userid,
            owner_id=None,
            source="企业微信",
        )
        row.crm_contact_id = contact.id
        row.crm_customer_id = customer.id
        row.normalize_status = "bound"
        row.normalized_by = user.id
        row.normalized_at = datetime.now(UTC)
    return {
        "customer_id": customer.id,
        "customer_name": customer.name,
        "contact_count": len(rows),
    }


async def batch_create_customer(
    session: AsyncSession,
    *,
    user: CurrentUser,
    contact_ids: list[int],
    company_key: str,
    payload: dict,
) -> dict:
    """整组新建一个客户，并把整组联系人挂到该客户下。"""
    rows = await _locked_contacts(session, contact_ids, company_key)
    data = dict(payload)
    if not _name(data.get("name")):
        raise AppError(ErrorCode.REQUIRED_FIELD_MISSING, "客户名称必填", 422)
    if data.get("source") is None:
        data["source"] = "企业微信"
    customer = await customer_service.create_customer(session, user, data)
    for row in rows:
        contact = await create_contact_for_customer(
            session,
            customer_id=customer.id,
            name=row.name or row.external_userid,
            owner_id=None,
            source="企业微信",
        )
        row.crm_contact_id = contact.id
        row.crm_customer_id = customer.id
        row.normalize_status = "created"
        row.normalized_by = user.id
        row.normalized_at = datetime.now(UTC)
    return {
        "customer_id": customer.id,
        "customer_name": customer.name,
        "contact_count": len(rows),
    }
