"""企业微信集成业务逻辑（PRD §8 / API §10）。

所有函数都不 commit，由接口层统一提交；抛出的 `WeComError` /
`WeComNotConfigured` 由接口层翻译成业务响应。

三块业务：
1. **同步**（§8.1 / §8.2）——部门、成员、外部联系人、跟进关系，每次写一条
   `wecom_sync_jobs` 流水；单条失败不让整批回滚，而是计入 fail_count。
2. **待归一**（§8.3）——外部联系人 ↔ CRM 客户的人工确认闭环。这里只做
   "列出来 + 给候选 + 执行绑定"，绝不自动绑。
3. **离职继承**（§8.4）——企微客户关系交给接管人，同时按 PRD 要求转移
   CRM 客户负责人、商机负责人、未完成任务；创建人与历史记录一律不动。
"""

import asyncio
import logging
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func, or_, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.data_scope import scoped_owner_ids
from app.core.deps import CurrentUser
from app.core.draft_visibility import private_draft
from app.core.errors import AppError, ErrorCode
from app.modules.contact_util import create_contact_for_customer, find_duplicate_customers
from app.modules.customer import duplicates as duplicate_service
from app.modules.customer import service as customer_service
from app.modules.customer.model import Contact, Customer, CustomerFollower
from app.modules.customer.visibility import customer_scope_clause_from
from app.modules.lead.model import Lead, LeadFollower
from app.modules.opportunity.model import Opportunity
from app.modules.sample.model import SAMPLE_OPEN_STATUSES, SAMPLE_STATUS_LABEL, SampleRequest
from app.modules.task.model import Task
from app.modules.user.model import Department, User
from app.modules.wecom import client as wecom_client
from app.modules.wecom.model import (
    CRM_OPEN_STATUSES,
    TRANSFER_KIND_LABEL,
    WECOM_OPEN_STATUSES,
    WeComExternalContact,
    WeComFollowRelationship,
    WeComSyncJob,
    WeComTransferItem,
    WeComUser,
)

logger = logging.getLogger(__name__)

# 同步任务的运行中进度。生产是单 worker（uvicorn --workers 1），
# 用进程内字典即可让前端每 3 秒轮询到“已拉/已核对多少联系人”；不落库，任务结束即清理。
_SYNC_PROGRESS: dict[int, dict] = {}

# 任务里"还没做完"的状态，离职继承时要把这些任务的负责人换掉
OPEN_TASK_STATUS = ("pending", "doing")

NORMALIZE_LABEL = {
    "pending": "待处理",
    "bound": "已关联客户",
    "created": "已建客户",
    # 2026-12-05 新口径：好友先落线索，不直接建客户。
    "leaded": "已生成线索",
    "ignored": "暂不处理",
}


def _to_datetime(value: object) -> datetime | None:
    """企微给的时间戳是秒级整数（偶尔是字符串），统一转成 datetime。"""
    if value in (None, "", 0, "0"):
        return None
    try:
        return datetime.fromtimestamp(int(value), tz=UTC)
    except (TypeError, ValueError):
        return None


async def start_job(
    session: AsyncSession, *, job_type: str, operator_id: int | None
) -> WeComSyncJob:
    job = WeComSyncJob(job_type=job_type, status="running", operator_id=operator_id)
    session.add(job)
    await session.flush()
    return job


def finish_job(
    job: WeComSyncJob,
    *,
    success: int,
    fail: int,
    error: str | None = None,
    detail: dict | None = None,
) -> None:
    job.success_count = success
    job.fail_count = fail
    job.finished_at = datetime.now(UTC)
    job.error_message = error
    if detail:
        job.detail = detail
    if error and success == 0:
        job.status = "failed"
    elif fail:
        job.status = "partial"
    else:
        job.status = "success"
    _SYNC_PROGRESS.pop(job.id, None)


# ---- 通讯录同步（PRD §8.1）------------------------------------------------


async def sync_departments(session: AsyncSession, *, user: CurrentUser) -> WeComSyncJob:
    """同步部门：按企微 department_id 映射到 CRM Department，缺失则新建。

    父子关系分两轮处理：先把所有部门落库拿到 CRM id，再回填 parent_id，
    否则子部门先于父部门返回时会挂空（企微不保证返回顺序）。
    """
    job = await start_job(session, job_type="department", operator_id=user.id)
    api = wecom_client.get_client()
    departments = await api.list_departments()

    existing = {
        row.wecom_department_id: row
        for row in (
            await session.execute(select(Department).where(Department.wecom_department_id.isnot(None)))
        ).scalars().all()
    }
    by_wecom_id: dict[str, Department] = {}
    success = 0
    for item in departments:
        wecom_id = str(item.get("id"))
        row = existing.get(wecom_id)
        if row is None:
            row = Department(name=str(item.get("name") or wecom_id), wecom_department_id=wecom_id)
            session.add(row)
        else:
            row.name = str(item.get("name") or row.name)
        by_wecom_id[wecom_id] = row
        success += 1
    await session.flush()

    # 第二轮：回填父子关系（企微根部门 parentid 为 0 或 1，不建立 CRM 父级）
    for item in departments:
        wecom_id = str(item.get("id"))
        parent_wecom_id = str(item.get("parentid") or "")
        row = by_wecom_id.get(wecom_id)
        if row is None:
            continue
        if parent_wecom_id in ("", "0", "1"):
            row.parent_id = None
        else:
            parent = by_wecom_id.get(parent_wecom_id)
            row.parent_id = parent.id if parent else None

    finish_job(job, success=success, fail=0, detail={"total": len(departments)})
    return job


async def sync_users(session: AsyncSession, *, user: CurrentUser) -> WeComSyncJob:
    """同步成员：写 wecom_users 映射，并把 users.wecom_userid 回填上。

    优先使用 CRM 的既有企微身份。仅在手机号唯一匹配到一名未绑定的在岗员工时自动绑定。
    都匹配不上就只留一条待处理的映射记录，**不自动建账号**——
    建账号涉及角色与数据权限，必须有人来定。
    """
    job = await start_job(session, job_type="user", operator_id=user.id)
    api = wecom_client.get_client()

    departments = await api.list_departments()
    root_id = next((int(item["id"]) for item in departments if str(item.get("parentid")) == "0"), None)
    full_scope = root_id is not None
    if root_id is None and departments:
        root_id = next((int(item["id"]) for item in departments if str(item.get("parentid")) == "1"),
                       int(departments[0]["id"]))

    members: list[dict] = []
    if root_id is not None:
        # fetch_child=1 一次拿全公司，避免逐部门重复拉
        members = await api.list_department_users(root_id, fetch_child=True)

    mapping_rows = {
        row.wecom_userid: row
        for row in (await session.execute(select(WeComUser))).scalars().all()
    }
    crm_by_wecom = {
        row.wecom_userid: row
        for row in (
            await session.execute(select(User).where(User.wecom_userid.isnot(None)))
        ).scalars().all()
    }

    success = 0
    unmatched: list[str] = []
    conflicts: list[str] = []
    seen_members: set[str] = set()
    now = datetime.now(UTC)
    for item in members:
        wecom_userid = str(item.get("userid") or "")
        if not wecom_userid:
            continue
        seen_members.add(wecom_userid)
        mobile = item.get("mobile")
        row = mapping_rows.get(wecom_userid)
        if row is None:
            row = WeComUser(wecom_userid=wecom_userid)
            session.add(row)

        crm_user = crm_by_wecom.get(wecom_userid)
        conflict = False
        if crm_user is None and mobile:
            candidates = (
                await session.execute(
                    select(User).where(User.mobile == mobile, User.status == "active")
                    .order_by(User.id).limit(2)
                )
            ).scalars().all()
            if len(candidates) == 1 and not candidates[0].wecom_userid:
                crm_user = candidates[0]
            elif candidates:
                conflict = True
        if crm_user is None and not conflict:
            # 企微成员不填手机号很常见；手机号匹配不到时按**姓名唯一匹配**兜底。
            # 只在同名、在职、且还没绑定企微的 CRM 账号唯一时自动认领；
            # 同名多人仍记为冲突，交人工处理。
            member_name = str(item.get("name") or "").strip()
            if member_name:
                by_name = (
                    await session.execute(
                        select(User).where(
                            User.name == member_name,
                            User.status == "active",
                            User.wecom_userid.is_(None),
                        ).order_by(User.id).limit(2)
                    )
                ).scalars().all()
                if len(by_name) == 1:
                    crm_user = by_name[0]
                elif by_name:
                    conflict = True

        row.user_id = crm_user.id if crm_user else None
        row.name = item.get("name")
        row.mobile = mobile
        row.email = item.get("email")
        row.position = item.get("position")
        row.status = str(item.get("status", ""))
        department_ids = item.get("department") or []
        row.wecom_department_ids = ",".join(str(x) for x in department_ids) or None
        row.sync_status = "synced" if crm_user else "conflict" if conflict else "pending"
        row.last_sync_at = now
        row.raw_data = item

        if crm_user is not None and crm_user.wecom_userid != wecom_userid:
            crm_user.wecom_userid = wecom_userid
        if crm_user is None:
            (conflicts if conflict else unmatched).append(f"{item.get('name') or wecom_userid}({wecom_userid})")
        success += 1

    not_returned = []
    if full_scope:
        for wecom_userid, row in mapping_rows.items():
            if wecom_userid not in seen_members:
                row.sync_status = "not_returned"
                not_returned.append(row.name or wecom_userid)

    finish_job(
        job,
        success=success,
        fail=0,
        detail={
            "total": len(members),
            # 这些人企微里有、CRM 里没有账号，需要人工建号并分角色
            "unmatched": unmatched,
            "conflicts": conflicts,
            "not_returned": not_returned,
        },
    )
    return job


# ---- 外部联系人与跟进关系（PRD §8.2）-------------------------------------


async def _lock_contact_sync(session: AsyncSession, *, wait: bool = True) -> bool:
    dialect = getattr(getattr(session, "bind", None), "dialect", None)
    if dialect is None or dialect.name != "postgresql":
        return True
    if wait:
        await session.execute(text("SELECT pg_advisory_xact_lock(hashtextextended('crm:wecom-contact-sync', 0))"))
        return True
    return bool(await session.scalar(text("SELECT pg_try_advisory_xact_lock(hashtextextended('crm:wecom-contact-sync', 0))")))


def _apply_contact_snapshot(row: WeComExternalContact, item: dict, now: datetime) -> None:
    row.name = item.get("name")
    row.type = str(item["type"]) if item.get("type") is not None else None
    row.avatar = item.get("avatar")
    row.corp_name = item.get("corp_name")
    row.gender = str(item["gender"]) if item.get("gender") is not None else None
    row.last_sync_at = now
    row.raw_data = item


def _apply_follow_snapshot(row: WeComFollowRelationship, item: dict, now: datetime) -> None:
    row.add_time = _to_datetime(item.get("createtime"))
    row.add_way = str(item["add_way"]) if item.get("add_way") is not None else None
    row.remark = item.get("remark")
    # 员工在企微填的手机号/企业名只挂在跟进关系上（remark_mobiles 是数组，
    # 企微页面只能填一个，取第一个即可）。2026-12-04 主人反馈「写了没同步」。
    mobiles = item.get("remark_mobiles") or []
    first_mobile = str(mobiles[0]).strip() if mobiles else ""
    row.remark_mobile = first_mobile or None
    corp_name = item.get("remark_corp_name")
    row.remark_corp_name = str(corp_name).strip() if corp_name else None
    row.description = item.get("description")
    row.state = item.get("state")
    row.tags_json = item.get("tags") or None
    row.last_sync_at = now
    if row.status == "deleted":
        row.status = "active"


async def _backfill_contact_mobiles(
    session: AsyncSession, external_ids: set[int]
) -> int:
    """把企微「备注手机号」补进已绑定 CRM 联系人的「手机」栏。

    为什么（2026-12-04 主人反馈）：手机号是员工在企微里手填的，只挂在跟进关系
    （`follow_user.remark_mobiles`）上，客户未实名的 `external_contact` 里根本
    没有手机字段 —— 于是以前无论同步多少次，客户详情「手机」永远空着。

    口径：**只在 CRM 手机为空时补**，人工维护过的号码一律不覆盖；一个联系人
    有多个跟进人、各自填了不同号码时**不写档案**（无法判断谁对，写错就会打错
    电话），冲突号码只在企微备注区按人展示。返回本轮补了多少个联系人。
    """
    if not external_ids:
        return 0
    links = (
        await session.execute(
            select(WeComExternalContact.id, WeComExternalContact.crm_contact_id).where(
                WeComExternalContact.id.in_(external_ids),
                WeComExternalContact.crm_contact_id.is_not(None),
            )
        )
    ).all()
    if not links:
        return 0
    relations = (
        await session.execute(
            select(WeComFollowRelationship).where(
                WeComFollowRelationship.external_contact_id.in_([i for i, _ in links]),
                WeComFollowRelationship.status == "active",
            )
        )
    ).scalars().all()
    # 多个跟进人可能各填一个号：收集成集合，**只有一个不同号码时才写档案**。
    # 不一致就宁可不写 —— 随便挑一条等于把别人的号当成客户正式号码，
    # 打个电话过去都不对；冲突时各自填的号仍在企微备注区按人展示。
    mobiles_by_external: dict[int, set[str]] = {}
    for relation in relations:
        mobile = (relation.remark_mobile or "").strip()
        if mobile:
            mobiles_by_external.setdefault(relation.external_contact_id, set()).add(mobile)
    crm_contacts = (
        await session.execute(
            select(Contact).where(Contact.id.in_([cid for _, cid in links]))
        )
    ).scalars().all()
    contact_by_id = {contact.id: contact for contact in crm_contacts}
    filled = 0
    for external_id, crm_contact_id in links:
        mobiles = mobiles_by_external.get(external_id) or set()
        contact = contact_by_id.get(crm_contact_id)
        if len(mobiles) != 1 or contact is None:
            continue
        if (contact.mobile or "").strip():
            continue
        contact.mobile = next(iter(mobiles))
        filled += 1
    return filled


async def sync_external_contacts(
    session: AsyncSession, *, user: CurrentUser, job: WeComSyncJob | None = None
) -> WeComSyncJob:
    """同步外部联系人。只落"企微侧事实"，不碰 CRM 客户与联系人。

    先按成员批量拉客户（一次最多 100 个成员），数据量大时仍不能占着网页
    请求（浏览器 30 秒就超时取消）。路由会先建好任务行、立即返回，再在后台
    用独立会话调用这里；`job` 由调用方传入时沿用那一行，避免重复建任务。
    """
    job = job or await start_job(session, job_type="external_contact", operator_id=user.id)
    api = wecom_client.get_client()
    await _lock_contact_sync(session)

    # 运行中进度只放进程内，不写 job.detail：后台任务持有 job 行锁，
    # 中途 commit 会把事务级 advisory lock 一起放掉，反而破坏同步互斥。
    progress_key = job.id
    _SYNC_PROGRESS[progress_key] = {
        "members_total": 0,
        "members_done": 0,
        "members_started": 0,
        "contacts_fetched": 0,
        "batch_index": 0,
        "batch_total": 0,
    }

    def update_progress(payload: dict) -> None:
        _SYNC_PROGRESS[progress_key] = payload

    try:
        contacts = await api.list_all_external_contacts(on_progress=update_progress)
    except Exception:
        _SYNC_PROGRESS.pop(progress_key, None)
        raise

    existing = {
        row.external_userid: row
        for row in (await session.execute(select(WeComExternalContact))).scalars().all()
    }
    now = datetime.now(UTC)
    success = 0
    for item in contacts:
        external_userid = str(item.get("external_userid") or "")
        if not external_userid:
            continue
        row = existing.get(external_userid)
        if row is None:
            row = WeComExternalContact(external_userid=external_userid)
            session.add(row)
        _apply_contact_snapshot(row, item, now)
        success += 1

    errors = getattr(contacts, "errors", [])
    empty_members = getattr(contacts, "empty_members", [])
    unlicensed_members = getattr(contacts, "unlicensed_members", [])
    finish_job(
        job, success=success, fail=len(errors),
        detail={
            "total": len(contacts),
            "failed_members": len(errors),
            "empty_members": empty_members,
            "unlicensed_members": unlicensed_members,
            "errors": errors,
        },
    )
    return job


async def _auto_follow_leads(
    session: AsyncSession, pairs: set[tuple[int, str]]
) -> int:
    """企微同事加了**已生成线索**的联系人时，补成线索共同跟进人。

    为什么需要：好友第一次生成线索后，企微镜像会置 `leaded`，后续“生成线索”
    不会再处理它。如果这时又有同事加了这个好友，只同步企微关系的话，这位同事
    在线索中心看不到 —— 与「企业微信加了的都要能看见」的口径不符。

    只补**从来没有过跟进关系**的人（软删记录也算）；已转客户/已归档/已删线索跳过，
    已转客户走客户跟进人那条自动补齐逻辑。
    """
    if not pairs:
        return 0
    lead_ids = {lead_id for lead_id, _ in pairs}
    leads = {
        row.id: row
        for row in (
            await session.execute(
                select(Lead).where(Lead.id.in_(lead_ids), Lead.deleted_at.is_(None))
            )
        ).scalars().all()
    }
    if not leads:
        return 0
    wecom_ids = {wecom_userid for _, wecom_userid in pairs if wecom_userid}
    accounts = (
        await session.execute(
            select(User.wecom_userid, User.id).where(
                User.wecom_userid.in_(wecom_ids), User.status == "active"
            )
        )
    ).all()
    by_wecom: dict[str, list[int]] = {}
    for wecom_userid, user_id in accounts:
        by_wecom.setdefault(wecom_userid, []).append(user_id)
    targets: dict[int, set[int]] = {}
    for lead_id, wecom_userid in pairs:
        lead = leads.get(lead_id)
        if lead is None or lead.converted_customer_id is not None or lead.status in ("converted", "invalid"):
            continue
        user_ids = by_wecom.get(wecom_userid, [])
        if len(user_ids) == 1:
            targets.setdefault(lead_id, set()).add(user_ids[0])
    if not targets:
        return 0
    existing = {
        (lead_id, user_id)
        for lead_id, user_id in (
            await session.execute(
                select(LeadFollower.lead_id, LeadFollower.user_id).where(
                    LeadFollower.lead_id.in_(targets)
                )
            )
        ).all()
    }
    added = 0
    for lead_id, user_ids in targets.items():
        for user_id in user_ids:
            if (lead_id, user_id) in existing:
                continue
            session.add(
                LeadFollower(
                    lead_id=lead_id,
                    user_id=user_id,
                    source="wecom_follow",
                    created_by=None,
                )
            )
            added += 1
    return added


async def _auto_follow_linked_customers(
    session: AsyncSession, pairs: set[tuple[int, str]]
) -> int:
    """企微同事加了**已归一客户**的联系人时，自动补成该客户的跟进人（2026-11-30 主人确认）。

    只补**从来没有过跟进关系**的人：
    - 私海、未删除客户才补（公海客户按定义没有跟进人）；
    - 企微成员必须唯一对应一名在职 CRM 用户（与客户导入同一口径）；
    - 被主管手工移除过的人（留有软删记录）不会因为企微关系还在被自动加回。
    """
    if not pairs:
        return 0
    wecom_ids = {wecom_userid for _, wecom_userid in pairs if wecom_userid}
    if not wecom_ids:
        return 0
    accounts = (
        await session.execute(
            select(User.wecom_userid, User.id).where(
                User.wecom_userid.in_(wecom_ids), User.status == "active"
            )
        )
    ).all()
    by_wecom: dict[str, list[int]] = {}
    for wecom_userid, user_id in accounts:
        by_wecom.setdefault(wecom_userid, []).append(user_id)
    targets: dict[int, set[int]] = {}
    for customer_id, wecom_userid in pairs:
        user_ids = by_wecom.get(wecom_userid, [])
        if len(user_ids) == 1:
            targets.setdefault(customer_id, set()).add(user_ids[0])
    if not targets:
        return 0
    visible = set(
        (
            await session.execute(
                select(Customer.id).where(
                    Customer.id.in_(targets),
                    Customer.deleted_at.is_(None),
                    Customer.pool_status != "public",
                )
            )
        ).scalars().all()
    )
    if not visible:
        return 0
    existing = {
        (customer_id, user_id)
        for customer_id, user_id in (
            await session.execute(
                select(CustomerFollower.customer_id, CustomerFollower.user_id).where(
                    CustomerFollower.customer_id.in_(visible)
                )
            )
        ).all()
    }
    added = 0
    for customer_id, user_ids in targets.items():
        if customer_id not in visible:
            continue
        for user_id in user_ids:
            if (customer_id, user_id) in existing:
                continue
            session.add(
                CustomerFollower(
                    customer_id=customer_id,
                    user_id=user_id,
                    source="wecom_follow",
                    created_by=None,
                )
            )
            added += 1
    if added:
        await session.flush()
    return added


async def sync_follow_relations(
    session: AsyncSession, *, user: CurrentUser, job: WeComSyncJob | None = None
) -> WeComSyncJob:
    """同步「谁加了谁」。同一个外部联系人可能有多个跟进成员，逐条 upsert。

    企微没有“一次返回全公司所有跟进关系”的接口：客户可能是被同事共享后
    才成为跟进人的，这类关系不会出现在该同事的客户列表/批量客户接口里，
    只能对每个联系人调 `externalcontact/get` 取完整 `follow_user`。
    旧实现逐条串行调用 5,000 多次、约半小时；这里保持同样的完整性，
    只把单条调用改成有上限的并发（默认 30 路），并上报进度。
    """
    job = job or await start_job(session, job_type="follow_relation", operator_id=user.id)
    api = wecom_client.get_client()
    await _lock_contact_sync(session)

    all_contacts = (
        await session.execute(select(WeComExternalContact))
    ).scalars().all()

    # 只同步“最近一轮完整外部联系人同步确实拉到”的联系人。企微里已经删掉/
    # 转走的客户，本地表还留着旧行，逐条调用只会永久返回 84061；生产曾因此
    # 每轮都报 80 条失败。用最近一次 **success** 的 external_contact 任务开始
    # 时间作为水位线：本轮被拉到的联系人会把 last_sync_at 刷到开始时间之后，
    # 水位线之前的就是企微已不再返回的陈旧联系人。
    #
    # 不能用 partial 任务当水位线：partial 表示有成员没拉到，那些成员名下的
    # 联系人也会停留在旧时间；若拿它当“已不存在”，会误删仍然有效的关系。
    last_external_started_at = await session.scalar(
        select(WeComSyncJob.started_at)
        .where(
            WeComSyncJob.job_type == "external_contact",
            WeComSyncJob.status == "success",
        )
        .order_by(WeComSyncJob.id.desc())
        .limit(1)
    )
    if last_external_started_at is None:
        contacts = all_contacts
        stale_contact_ids: set[int] = set()
    else:
        contacts = [
            contact for contact in all_contacts
            if contact.last_sync_at is None or contact.last_sync_at >= last_external_started_at
        ]
        current_ids = {contact.id for contact in contacts}
        stale_contact_ids = {contact.id for contact in all_contacts} - current_ids

    existing = {
        (row.external_contact_id, row.wecom_userid): row
        for row in (await session.execute(select(WeComFollowRelationship))).scalars().all()
    }
    relations_by_contact: dict[int, list[WeComFollowRelationship]] = {}
    for (contact_id, _), row in existing.items():
        relations_by_contact.setdefault(contact_id, []).append(row)
    now = datetime.now(UTC)
    success = 0
    fail = 0
    errors: list[str] = []
    #: 本轮**确实拉到**的 (联系人, 成员) 对。用来把"企微侧已经删掉的关系"标失效 ——
    #: 见下面 `stale` 那段：原实现只 upsert、从不删除也不标失效，于是企微里删掉的
    #: 跟进关系在 CRM 里永远是 `active`，还会被离职交接清单捞出来发起转接
    #: （2026-10-14 审查）。`model.py` 的注释早就写了 `deleted 已删除`，但全模块
    #: 从未写入过它。
    seen: set[tuple[int, str]] = set()
    #: 已归一客户的联系人，本轮拉到的所有跟进成员；交给 `_auto_follow_linked_customers` 补成跟进人。
    linked_pairs: set[tuple[int, str]] = set()
    #: 已生成线索的联系人，本轮拉到的跟进成员；交给 `_auto_follow_leads` 补成共同跟进人。
    lead_pairs: set[tuple[int, str]] = set()
    lead_by_ext = {
        ext: lead_id
        for ext, lead_id in (
            await session.execute(
                select(Lead.external_userid, Lead.id).where(
                    Lead.external_userid.is_not(None), Lead.deleted_at.is_(None)
                )
            )
        ).all()
        if ext
    }
    #: 有拉取失败的成员，本轮**不能**据此判"谁被删了"（失败≠不存在）。
    contacts_failed: set[int] = set()
    #: 企微明确返回 84061 的联系人：已不是外部联系人，关系可安全标删除。
    contacts_missing: set[int] = set()
    missing_contacts = 0
    missing_relations = 0

    # 单条 get 并发跑，避免 5,000 次串行把一轮拖到半小时。
    # 企微官方频率上限是每企业单接口 1 万次/分；30 路、单次约 0.35 秒，
    # 约 5,000 次/分，留一半余量；生产全量 5,094 个联系人实测 79 秒、无 45009。
    # 并发只用于网络请求，数据库仍由主协程顺序写。
    progress_key = job.id
    total_contacts = len(contacts)
    _SYNC_PROGRESS[progress_key] = {
        "contacts_total": total_contacts,
        "contacts_done": 0,
        "contacts_fetched": 0,
    }
    completed = 0
    concurrency = max(1, min(32, settings.wecom_follow_lookup_concurrency))
    semaphore = asyncio.Semaphore(concurrency)

    async def fetch_follow_users(
        contact: WeComExternalContact,
    ) -> tuple[WeComExternalContact, list[dict[str, Any]] | None, Exception | None]:
        nonlocal completed
        async with semaphore:
            try:
                follow_users = await api.get_follow_users(contact.external_userid)
                error = None
            except Exception as exc:  # 单条失败不影响整批
                follow_users = None
                error = exc
            completed += 1
            _SYNC_PROGRESS[progress_key] = {
                "contacts_total": total_contacts,
                "contacts_done": completed,
                "contacts_fetched": completed,
            }
            return contact, follow_users, error

    try:
        results = await asyncio.gather(*(fetch_follow_users(contact) for contact in contacts))
    except BaseException:
        _SYNC_PROGRESS.pop(progress_key, None)
        raise

    for contact, follow_users, error in results:
        if error is not None:
            if (isinstance(error, wecom_client.WeComError)
                    and error.errcode == 84061
                    and error.api == "externalcontact/get"):
                # 84061 = 这个 external_userid 已不是本企业的外部联系人。
                # 不是接口故障，重试不会变好；把这个联系人的跟进关系标删除，
                # 不再计入失败，否则旧客户会每轮都失败、永远清不掉。
                missing_contacts += 1
                contacts_missing.add(contact.id)
                for row in relations_by_contact.get(contact.id, []):
                    if row.status == "active":
                        row.status = "deleted"
                        missing_relations += 1
                continue
            fail += 1
            contacts_failed.add(contact.id)
            errors.append(f"{contact.external_userid}: {wecom_client.safe_error_text(error)[:80]}")
            continue
        for item in follow_users or []:
            wecom_userid = str(item.get("userid") or "")
            if not wecom_userid:
                continue
            seen.add((contact.id, wecom_userid))
            if contact.crm_customer_id is not None:
                linked_pairs.add((contact.crm_customer_id, wecom_userid))
            elif contact.external_userid in lead_by_ext:
                # 已生成线索、但还没转客户：新加他的同事也要能看到这条线索。
                lead_pairs.add((lead_by_ext[contact.external_userid], wecom_userid))
            row = existing.get((contact.id, wecom_userid))
            if row is None:
                row = WeComFollowRelationship(
                    external_contact_id=contact.id, wecom_userid=wecom_userid
                )
                session.add(row)
            _apply_follow_snapshot(row, item, now)
            success += 1

    # 水位线之前、上一轮外部联系人同步没再返回的联系人：企微侧已经没有了，
    # 直接标删除，不再调用接口，避免它们每轮都失败。
    stale = 0
    for contact_id in stale_contact_ids:
        for row in relations_by_contact.get(contact_id, []):
            if row.status == "active":
                row.status = "deleted"
                stale += 1

    auto_followers = await _auto_follow_linked_customers(session, linked_pairs)
    lead_followers_added = await _auto_follow_leads(session, lead_pairs)
    # 本轮拉到的备注手机号，补齐绑定联系人的「手机」（空才补，不覆盖人工值）。
    mobiles_filled = await _backfill_contact_mobiles(
        session, {contact.id for contact in contacts}
    )

    # 只核对本轮拉取成功的联系人，包括确实没有跟进人的联系人。
    for key, row in existing.items():
        if (key[0] in contacts_failed
                or key[0] in contacts_missing
                or key[0] in stale_contact_ids):
            continue
        if key not in seen and row.status == "active":
            row.status = "deleted"
            stale += 1

    finish_job(
        job,
        success=success,
        fail=fail,
        error="；".join(errors[:5]) if errors else None,
        detail={
            "total": len(all_contacts),
            "checked": len(contacts),
            "skipped_stale_contacts": len(stale_contact_ids),
            "missing_contacts": missing_contacts,
            "missing_relations": missing_relations,
            "marked_deleted": stale,
            "auto_followers": auto_followers,
            "lead_followers_added": lead_followers_added,
            "contact_mobiles_filled": mobiles_filled,
        },
    )
    if 0 < fail < len(contacts):
        job.status = "partial"
    return job


async def refresh_contact_follows(
    session: AsyncSession, *, external_contact_id: int
) -> dict:
    """只刷新**一个**联系人的跟进人与备注（客户详情里的「刷新企微」）。

    为什么需要（2026-12-04 主人反馈）：全量「同步跟进关系」要逐条调 5,000 多次
    企微接口、约 80 秒，只是想看某个客户刚改的备注时等待不划算。这里对单个
    `external_userid` 调一次 `externalcontact/get`，只 upsert 这个联系人的
    跟进关系，口径与全量同步一致：拉到的更新、拉不到的 active 关系标 deleted。

    `remark_shared` 是 CRM 自己的共享开关，`_apply_follow_snapshot` 不碰它，
    所以飞完不会把员工勾过的「共享」清掉。
    """
    contact = await session.get(WeComExternalContact, external_contact_id)
    if contact is None:
        raise AppError(ErrorCode.NOT_FOUND, "企业微信联系人不存在", 404)

    api = wecom_client.get_client()
    follow_users = await api.get_follow_users(contact.external_userid)

    existing = {
        row.wecom_userid: row
        for row in (
            await session.execute(
                select(WeComFollowRelationship).where(
                    WeComFollowRelationship.external_contact_id == contact.id
                )
            )
        ).scalars().all()
    }
    now = datetime.now(UTC)
    seen: set[str] = set()
    added = 0
    updated = 0
    for item in follow_users:
        wecom_userid = str(item.get("userid") or "")
        if not wecom_userid:
            continue
        seen.add(wecom_userid)
        row = existing.get(wecom_userid)
        if row is None:
            row = WeComFollowRelationship(
                external_contact_id=contact.id, wecom_userid=wecom_userid
            )
            session.add(row)
            added += 1
        else:
            updated += 1
        _apply_follow_snapshot(row, item, now)

    # 企微侧已经没有的跟进人：关系标删除，不留“永远 active 的幽灵关系”。
    removed = 0
    for wecom_userid, row in existing.items():
        if wecom_userid not in seen and row.status == "active":
            row.status = "deleted"
            removed += 1

    auto_followers = 0
    lead_followers_added = 0
    if contact.crm_customer_id is not None and seen:
        auto_followers = await _auto_follow_linked_customers(
            session, {(contact.crm_customer_id, wecom_userid) for wecom_userid in seen}
        )
    elif seen:
        lead_id = await session.scalar(
            select(Lead.id).where(
                Lead.external_userid == contact.external_userid,
                Lead.deleted_at.is_(None),
            )
        )
        if lead_id is not None:
            lead_followers_added = await _auto_follow_leads(
                session, {(lead_id, wecom_userid) for wecom_userid in seen}
            )
    # 单条刷新同样补齐「手机」：主人现在就是靠这个按钮验证刚填的手机号。
    mobiles_filled = await _backfill_contact_mobiles(session, {contact.id})

    await session.commit()
    return {
        "external_contact_id": contact.id,
        "followers": sorted(seen),
        "added": added,
        "updated": updated,
        "removed": removed,
        "auto_followers": auto_followers,
        "lead_followers_added": lead_followers_added,
        "contact_mobiles_filled": mobiles_filled,
    }


_RELATION_REMOVALS = {"del_external_contact", "del_follow_user"}
_CONTACT_CHANGES = {"add_external_contact", "edit_external_contact"} | _RELATION_REMOVALS


def contact_change_id(event: dict) -> str | None:
    external_id = event.get("ExternalUserID")
    change_type = event.get("ChangeType")
    if (event.get("Event") == "change_external_contact"
            and isinstance(change_type, str) and change_type in _CONTACT_CHANGES
            and isinstance(external_id, str) and 0 < len(external_id.strip()) <= 128):
        return external_id.strip()
    return None


async def _sync_contact_change(session: AsyncSession, event: dict, external_id: str) -> None:
    api = wecom_client.get_client()
    now = datetime.now(UTC)
    contact = await session.scalar(select(WeComExternalContact).where(
        WeComExternalContact.external_userid == external_id,
    ))
    try:
        item = await api.get_external_contact(external_id)
    except wecom_client.WeComError as error:
        # A deletion may make the contact invisible to this app. Only retire the named relation.
        user_id = event.get("UserID")
        if (error.errcode != 84061 or error.api != "externalcontact/get"
                or event["ChangeType"] not in _RELATION_REMOVALS
                or not isinstance(user_id, str) or not user_id):
            raise
        if contact is not None:
            await session.execute(update(WeComFollowRelationship).where(
                WeComFollowRelationship.external_contact_id == contact.id,
                WeComFollowRelationship.wecom_userid == user_id,
                WeComFollowRelationship.status == "active",
            ).values(status="deleted", last_sync_at=now))
        return

    followers = await api.get_follow_users(external_id)
    if contact is None:
        contact = WeComExternalContact(external_userid=external_id)
        session.add(contact)
    _apply_contact_snapshot(contact, item, now)
    await session.flush()
    existing = {row.wecom_userid: row for row in (await session.scalars(
        select(WeComFollowRelationship).where(WeComFollowRelationship.external_contact_id == contact.id)
    )).all()}
    for follower in followers:
        user_id = str(follower["userid"])
        row = existing.pop(user_id, None)
        if row is None:
            row = WeComFollowRelationship(external_contact_id=contact.id, wecom_userid=user_id)
            session.add(row)
        _apply_follow_snapshot(row, follower, now)
    for row in existing.values():
        if row.status == "active":
            row.status = "deleted"
            row.last_sync_at = now
    if contact.crm_customer_id is not None:
        await _auto_follow_linked_customers(
            session,
            {(contact.crm_customer_id, str(follower["userid"])) for follower in followers},
        )
    else:
        lead_id = await session.scalar(
            select(Lead.id).where(
                Lead.external_userid == contact.external_userid,
                Lead.deleted_at.is_(None),
            )
        )
        if lead_id is not None:
            await _auto_follow_leads(
                session,
                {(lead_id, str(follower["userid"])) for follower in followers},
            )


async def sync_contact_events(session: AsyncSession) -> None:
    """同步入口按分钟消费；失败的事件留到下一轮，每条最多尝试五次。"""
    cursor = 0
    for _ in range(10):
        if not await _lock_contact_sync(session, wait=False):
            return
        job = await session.scalar(select(WeComSyncJob).where(
            WeComSyncJob.job_type == "contact_event", WeComSyncJob.status == "running",
            WeComSyncJob.id > cursor,
        ).order_by(WeComSyncJob.id).limit(1).with_for_update(skip_locked=True))
        if job is None:
            return
        cursor = job.id
        event = (job.detail or {}).get("event") or {}
        external_id = contact_change_id(event)
        if external_id is None:
            finish_job(job, success=0, fail=1, error="企微事件缺少有效的联系人信息")
        else:
            try:
                async with session.begin_nested():
                    await _sync_contact_change(session, event, external_id)
            except Exception as error:
                job.fail_count += 1
                job.error_message = "企业微信联系人同步失败"
                if isinstance(error, wecom_client.WeComError):
                    job.error_message += f"（企微错误码 {error.errcode}）"
                if job.fail_count >= 5:
                    finish_job(job, success=0, fail=job.fail_count, error=job.error_message)
                logger.warning("企微联系人事件 %s 同步失败，第 %s 次，原因类型 %s", cursor,
                               job.fail_count, type(error).__name__)
            else:
                finish_job(job, success=1, fail=job.fail_count)
                job.status = "success"
        await session.commit()


# ---- 待归一（PRD §8.3）----------------------------------------------------


async def unbound_contacts(
    session: AsyncSession, *, keyword: str | None, page: int, page_size: int,
    hold_reason: str | None = None, viewer_id: int | None = None, exceptions_only: bool = False,
) -> tuple[list[dict], int]:
    """待归一列表：归一状态仍为 pending 的外部联系人，按 id 倒序。

    多人跟进的客户不再扣住（绑定的员工都成为跟进人），卡住的只剩
    没有可绑定员工、联系人姓名缺失或超长等真正会阻止生成线索的情况。
    """
    # 与「生成线索预览」同一套判定：列表只标真正会卡住线索的原因。
    # 旧「企微建客户」的同名客户/公司简称等原因不再出现在这里，避免页面
    # 提示“暂不生成”，预览却把同一条算进可生成。
    from app.modules.wecom.lead_import import lead_hold_details

    hold_reasons = await lead_hold_details(session)
    # 线索口径没有“同组相关联系人”这种提示，保留空映射给前端兼容。
    hold_peers: dict[int, list[str]] = {}

    stmt = select(WeComExternalContact.id).where(
        WeComExternalContact.normalize_status == "pending"
    )
    if keyword:
        like = f"%{keyword.strip()}%"
        stmt = stmt.where(
            or_(
                WeComExternalContact.name.ilike(like),
                WeComExternalContact.corp_name.ilike(like),
                WeComExternalContact.raw_data['corp_full_name'].as_string().ilike(like),
            )
        )
    ids = list((await session.execute(stmt)).scalars().all())
    if exceptions_only:
        ids = [cid for cid in ids if cid in hold_reasons]
    if hold_reason:
        ids = [contact_id for contact_id in ids if hold_reasons.get(contact_id) == hold_reason]
    total = len(ids)
    ids.sort(key=lambda cid: -cid)
    page_ids = ids[(page - 1) * page_size : page * page_size]
    rows = (
        await session.execute(
            select(WeComExternalContact).where(WeComExternalContact.id.in_(page_ids))
        )
    ).scalars().all() if page_ids else []
    order = {cid: index for index, cid in enumerate(page_ids)}
    rows = sorted(rows, key=lambda row: order[row.id])

    # 每条带上跟进员工，界面要显示"谁加的"
    contact_ids = [row.id for row in rows]
    follows = (
        await session.execute(
            select(WeComFollowRelationship).where(
                WeComFollowRelationship.external_contact_id.in_(contact_ids)
            )
        )
    ).scalars().all() if contact_ids else []
    # 展示姓名与账号绑定分开：尚未开通CRM的员工也能显示企微通讯录姓名。
    follower_ids = {item.wecom_userid for item in follows}
    names = {}
    crm_accounts: dict[str, tuple[int, str | None]] = {}
    if follower_ids:
        crm_rows = (await session.execute(
            select(User.wecom_userid, User.id, User.name).where(User.wecom_userid.in_(follower_ids))
        )).all()
        crm_accounts.update({uid: (user_id, name) for uid, user_id, name in crm_rows})
        names.update({uid: name.strip() for uid, _user_id, name in crm_rows if name and name.strip()})
        directory_names = (await session.execute(
            select(WeComUser.wecom_userid, WeComUser.name).where(WeComUser.wecom_userid.in_(follower_ids))
        )).all()
        names.update({uid: name.strip() for uid, name in directory_names if name and name.strip()})
    # 备注是员工私产：列表只回“我的备注”和“别人已共享的备注”，
    # 未共享的一律不下发（2026-12-03 主人确认）。
    me_wecom = None
    if viewer_id is not None:
        me_wecom = (
            await session.execute(select(User.wecom_userid).where(User.id == viewer_id))
        ).scalar_one_or_none()
    follow_index: dict[int, list[dict]] = {}
    for item in follows:
        account = crm_accounts.get(item.wecom_userid)
        mine = bool(me_wecom) and item.wecom_userid == me_wecom
        visible = mine or bool(item.remark_shared)
        follow_index.setdefault(item.external_contact_id, []).append(
            {
                "wecom_userid": item.wecom_userid,
                "name": names.get(item.wecom_userid),
                "crm_user_id": account[0] if account else None,
                "crm_user_name": account[1] if account else None,
                "add_time": item.add_time,
                "add_way": item.add_way,
                "remark": item.remark if visible else None,
                "mine": mine,
                "shared": bool(item.remark_shared),
                "has_remark": bool((item.remark or "").strip()),
                "status": item.status,
            }
        )

    # 与「预览导入」同一套判定：每条为什么不能自动导入，直接标在名单上。
    return [
        {
            "id": row.id,
            "external_userid": row.external_userid,
            "name": row.name,
            "corp_name": row.corp_name,
            "corp_full_name": (
                str(row.raw_data.get("corp_full_name") or "").strip() or None
                if isinstance(row.raw_data, dict) else None
            ),
            "avatar": row.avatar,
            "type": row.type,
            "normalize_status": row.normalize_status,
            "normalize_status_label": NORMALIZE_LABEL.get(row.normalize_status, row.normalize_status),
            "last_sync_at": row.last_sync_at,
            "followers": follow_index.get(row.id, []),
            "my_remark": next(
                (f["remark"] for f in follow_index.get(row.id, [])
                 if f["mine"] and f["remark"]), None
            ),
            "shared_remarks": [
                {"owner_name": f["name"], "remark": f["remark"]}
                for f in follow_index.get(row.id, [])
                if f["shared"] and not f["mine"] and f["remark"]
            ],
            "import_hold_reason": hold_reasons.get(row.id),
            "import_hold_peers": hold_peers.get(row.id, []),
        }
        for row in rows
    ], int(total)


async def unbound_candidates(session: AsyncSession, contact_id: int, *, user: CurrentUser) -> dict:
    """按外部联系人的企业名或姓名推荐候选客户，供人工核定。"""
    row = await session.get(WeComExternalContact, contact_id)
    if row is None:
        raise AppError(ErrorCode.NOT_FOUND, "企业微信联系人不存在", 404)

    from app.modules.wecom.customer_import import company_names

    full_name, short_name = company_names(row)
    company_name = full_name or short_name
    owner_ids = await scoped_owner_ids(session, user)
    matches = await find_duplicate_customers(
        session,
        company_name=company_name or row.name,
        customer_type="企业" if company_name else "个人",
        mobile=None,
        owner_ids=owner_ids,
    )
    # 个人微信只有昵称，姓名完全一致也不够自动判重（similarity_score 会把
    # “只有姓名”的个人匹配压回 0）。但左侧已经提示“已有同名个人客户”，
    # 右侧不能又说“没找到候选”——把精确同名的个人客户单独列出来，只作为
    # 人工确认候选，不自动关联。
    if not company_name and (row.name or '').strip():
        name = row.name.strip()
        stmt = select(Customer).where(
            Customer.deleted_at.is_(None),
            Customer.status == 'active',
            Customer.pool_status != 'public',
            Customer.customer_type == '个人',
            func.lower(func.trim(Customer.name)) == name.casefold(),
        )
        if owner_ids is not None:
            stmt = stmt.where(customer_scope_clause_from(owner_ids))
        exact_rows = (await session.execute(stmt.order_by(Customer.id).limit(5))).scalars().all()
        existing_ids = {item['id'] for item in matches}
        for customer in exact_rows:
            if customer.id in existing_ids:
                continue
            matches.append({
                'id': customer.id,
                'name': customer.name,
                'level': customer.level,
                'region': customer.region,
                'owner_id': None,
                'pool_status': customer.pool_status,
                'score': 0,
                'reasons': ['客户姓名一致，需人工确认'],
            })
    return {
        "contact": {
            "id": row.id,
            "external_userid": row.external_userid,
            "name": row.name,
            "corp_name": row.corp_name,
            "avatar": row.avatar,
            "normalize_status": row.normalize_status,
        },
        "candidates": matches,
    }


async def linked_contacts(session: AsyncSession, user: CurrentUser, customer_id: int) -> list[dict]:
    await customer_service.get_visible_customer(session, user, customer_id)
    rows = await session.execute(
        select(WeComExternalContact.id, WeComExternalContact.name, WeComExternalContact.crm_contact_id)
        .where(
            WeComExternalContact.crm_customer_id == customer_id,
            WeComExternalContact.crm_contact_id.is_not(None),
        )
        .order_by(WeComExternalContact.id)
    )
    return [{"id": row.id, "name": row.name, "crm_contact_id": row.crm_contact_id} for row in rows]


async def company_contacts(session: AsyncSession, user: CurrentUser, customer_id: int) -> list[dict]:
    """同公司联系人（2026-11-30 主人确认）：按企微资料里的公司简称，列出同一公司下
    挂在**其他客户档案**上的联系人，供客户详情「联系人」区域一并展示。

    只覆盖「只有公司简称、没有企业全称」的联系人：这类客户按人建了个人客户，
    彼此不会自动归到一个客户；有企业全称的导入时已经合成一个客户，不需要跨档案列。
    结果按客户数据范围过滤，看不到的客户不会出现。
    """
    await customer_service.get_visible_customer(session, user, customer_id)
    own_rows = (
        await session.execute(
            select(WeComExternalContact).where(
                WeComExternalContact.crm_customer_id == customer_id,
                WeComExternalContact.crm_contact_id.is_not(None),
            )
        )
    ).scalars().all()
    keys: set[str] = set()
    for row in own_rows:
        raw = row.raw_data if isinstance(row.raw_data, dict) else {}
        if str(raw.get("corp_full_name") or "").strip():
            return []
        short = (row.corp_name or "").strip()
        if short:
            keys.add(short.casefold())
    if not keys:
        return []
    stmt = (
        select(WeComExternalContact, Customer)
        .join(Customer, Customer.id == WeComExternalContact.crm_customer_id)
        .where(
            WeComExternalContact.crm_customer_id.is_not(None),
            WeComExternalContact.crm_customer_id != customer_id,
            WeComExternalContact.crm_contact_id.is_not(None),
            Customer.deleted_at.is_(None),
            func.lower(func.trim(WeComExternalContact.corp_name)).in_(keys),
        )
    )
    scope = customer_scope_clause_from(await scoped_owner_ids(session, user))
    if scope is not None:
        stmt = stmt.where(scope)
    rows = (await session.execute(stmt.order_by(WeComExternalContact.id))).all()
    return [
        {
            "id": contact.id,
            "name": contact.name,
            "company": contact.corp_name,
            "customer_id": customer.id,
            "customer_name": customer.name,
        }
        for contact, customer in rows
    ]


async def unlink_customer(
    session: AsyncSession, user: CurrentUser, customer_id: int, contact_id: int, expected_crm_contact_id: int,
) -> dict:
    # 与关联、客户合并采用同一加锁顺序。
    await customer_service.get_visible_customer(session, user, customer_id, for_update=True)
    row = (await session.execute(
        select(WeComExternalContact)
        .where(WeComExternalContact.id == contact_id, WeComExternalContact.crm_customer_id == customer_id)
        .with_for_update().execution_options(populate_existing=True)
    )).scalar_one_or_none()
    if row is None or row.crm_contact_id != expected_crm_contact_id:
        raise AppError(ErrorCode.VERSION_CONFLICT, "企微关联已变化，请刷新后核对。", 409)
    before = {
        "crm_customer_id": row.crm_customer_id,
        "crm_contact_id": row.crm_contact_id,
        "normalize_status": row.normalize_status,
    }
    row.crm_customer_id = None
    row.crm_contact_id = None
    row.normalize_status = "pending"
    row.normalized_by = None
    row.normalized_at = None
    return before


async def bind_customer(
    session: AsyncSession,
    *,
    user: CurrentUser,
    contact_id: int,
    customer_id: int,
    is_primary: bool | None = None,
) -> dict:
    """把企微外部联系人关联到已有客户：建一条 CRM Contact 并回填关联。"""
    # 客户合并也会改企微关联，两条路径都按客户在前的顺序加锁。
    customer = await customer_service.get_visible_customer(session, user, customer_id, for_update=True)
    row = (await session.execute(
        select(WeComExternalContact).where(WeComExternalContact.id == contact_id)
        .with_for_update().execution_options(populate_existing=True)
    )).scalars().first()
    if row is None:
        raise AppError(ErrorCode.NOT_FOUND, "企业微信联系人不存在", 404)
    if row.crm_contact_id:
        raise AppError(ErrorCode.PARAM_ERROR, "这条联系人已经归一过了", 422)

    contact = await create_contact_for_customer(
        session,
        customer_id=customer.id,
        name=row.name or row.external_userid,
        owner_id=None,
        source="企业微信",
        is_primary=is_primary,
    )
    row.crm_contact_id = contact.id
    row.crm_customer_id = customer.id
    row.normalize_status = "bound"
    row.normalized_by = user.id
    row.normalized_at = datetime.now(UTC)
    return {"contact_id": contact.id, "customer_id": customer.id, "customer_name": customer.name}


async def create_customer_from_contact(
    session: AsyncSession,
    *,
    user: CurrentUser,
    contact_id: int,
    payload: dict,
) -> dict:
    """给待归一联系人建新客户，并顺手把这名联系人挂上去。"""
    row = (await session.execute(
        select(WeComExternalContact).where(WeComExternalContact.id == contact_id)
        .with_for_update().execution_options(populate_existing=True)
    )).scalars().first()
    if row is None:
        raise AppError(ErrorCode.NOT_FOUND, "企业微信联系人不存在", 404)
    if row.crm_contact_id:
        raise AppError(ErrorCode.PARAM_ERROR, "这条联系人已经归一过了", 422)

    data = dict(payload)
    if data.get("source") is None:
        data["source"] = "企业微信"
    customer = await customer_service.create_customer(session, user, data)
    contact = await create_contact_for_customer(
        session,
        customer_id=customer.id,
        name=row.name or row.external_userid,
        source="企业微信",
        owner_id=None,
    )
    row.crm_contact_id = contact.id
    row.crm_customer_id = customer.id
    row.normalize_status = "created"
    row.normalized_by = user.id
    row.normalized_at = datetime.now(UTC)
    return {
        "customer_id": customer.id,
        "customer_name": customer.name,
        "contact_id": contact.id,
    }


async def ignore_contact(
    session: AsyncSession, *, user: CurrentUser, contact_id: int, reason: str | None = None
) -> WeComExternalContact:
    """暂不处理：留在库里但不再出现在待归一列表（PRD §8.3 的第三个出口）。"""
    row = (await session.execute(
        select(WeComExternalContact).where(WeComExternalContact.id == contact_id)
        .with_for_update().execution_options(populate_existing=True)
    )).scalars().first()
    if row is None:
        raise AppError(ErrorCode.NOT_FOUND, "企业微信联系人不存在", 404)
    if row.normalize_status != "pending" or row.crm_contact_id or row.crm_customer_id:
        raise AppError(ErrorCode.VERSION_CONFLICT, "该好友已处理，请刷新列表", 409)
    row.normalize_status = "ignored"
    row.normalized_by = user.id
    row.normalized_at = datetime.now(UTC)
    if reason:
        raw = dict(row.raw_data or {})
        raw["ignore_reason"] = reason
        row.raw_data = raw
    return row


# ---- 离职继承（PRD §8.4）--------------------------------------------------


async def collect_transfer_scope(
    session: AsyncSession,
    *,
    handover: User,
    takeover: User,
    warnings: list[str] | None = None,
) -> dict[str, list[dict]]:
    """盘点离职人名下**要交接的东西**，按类别返回逐项清单。

    这是**预览和执行共用的同一份清单**：页面上看到的和实际会动的必须完全一致，
    否则"清单里明明没有、执行时却改了"就成了新的黑箱。

    每项固定带这几个字段，界面照着渲染即可：
      - `kind` 类别、`business_id` 对象 id、`label` 人看的标识；
      - `status` 现状（人话）；
      - `blocked_reason` **不能交接**的原因（能交接则为空）。
    """
    scope: dict[str, list[dict]] = {kind: [] for kind in TRANSFER_KIND_LABEL}
    #: 本函数产生的提示（当前只有"离职人没绑企微"一条）；调用方传了列表就并进去。
    local_warnings: list[str] = [] if warnings is None else warnings

    # ---- 客户：离职人是有效跟进人的都要交接（客户没有默认负责人） ----
    from app.modules.customer.model import CustomerFollower

    customers = (
        await session.execute(
            select(Customer)
            .where(
                Customer.deleted_at.is_(None),
                Customer.id.in_(
                    select(CustomerFollower.customer_id).where(
                        CustomerFollower.user_id == handover.id,
                        CustomerFollower.deleted_at.is_(None),
                    )
                ),
            )
        )
    ).scalars().all()
    for customer in customers:
        scope["customer"].append(
            {
                "kind": "customer",
                "business_id": customer.id,
                "label": customer.name,
                "status": "待交接",
                "blocked_reason": (
                    "处于撞单争议中，自动改派已冻结，等主管裁定后再交接"
                    if await duplicate_service.is_disputed(session, customer.id)
                    else None
                ),
            }
        )

    # ---- 商机 ----
    for opportunity in (
        await session.execute(
            select(Opportunity).where(
                Opportunity.owner_id == handover.id, Opportunity.deleted_at.is_(None)
            )
        )
    ).scalars().all():
        scope["opportunity"].append(
            {
                "kind": "opportunity",
                "business_id": opportunity.id,
                "label": opportunity.title,
                "status": "跟进中",
                "blocked_reason": None,
            }
        )

    # ---- 未完成任务（已完成的属于历史记录，不在此列）----
    for task in (
        await session.execute(
            select(Task).where(
                Task.owner_id == handover.id, Task.status.in_(OPEN_TASK_STATUS)
            )
        )
    ).scalars().all():
        scope["task"].append(
            {
                "kind": "task",
                "business_id": task.id,
                "label": task.title,
                "status": "待办" if task.status == "pending" else "进行中",
                "blocked_reason": None,
            }
        )

    # ---- 打样单：**这部分原来整块漏了**（返工单 6.6）----
    # 打样列表和详情的可见性按 `SampleRequest.owner_id` 判（见 sample/service
    # 的 ensure_in_scope）。客户交给新人、打样还挂在离职人名下的话，
    # 接手人打开打样列表根本看不到它，也就没法继续跟——单子成了没人管的孤儿。
    # 打样有**两个责任字段**，都要看，而且各自可能挂在离职人名下：
    #   - `owner_id`            : 跟单责任 —— 列表/详情的可见性按它判
    #                             （见 sample/service 的 ensure_in_scope）；
    #   - `production_owner_id` : 生产责任 —— 车间照谁的单做。
    # 此前只盘跟单、执行也只改跟单，**离职人担任生产责任人的单子没人接**
    # （第六批审查第 4 条）。两者分开成项，可以各自指定接手人。
    #
    # 只交接**没结束**的打样：驳回作废、已归档的不该再算"接手人的活"。
    open_samples = (
        await session.execute(
            select(SampleRequest).where(
                SampleRequest.status.in_(SAMPLE_OPEN_STATUSES),
                # 已软删的不算"接手人的活"（2026-10-15）：单子已经被当作没建过
                SampleRequest.deleted_at.is_(None),
                or_(
                    ~private_draft(SampleRequest), SampleRequest.owner_id == handover.id,
                    SampleRequest.production_owner_id == handover.id,
                ),
            )
        )
    ).scalars().all()
    for sample in open_samples:
        status_label = SAMPLE_STATUS_LABEL.get(sample.status, sample.status)
        confirm_label = (
            "客户已确认"
            if (sample.confirm_status or "pending") == "accepted"
            else "待客户确认"
        )
        # 每个责任字段**只看它自己**是不是离职人：同一个人可能只担其中一项，
        # 也可能两项都担（那就出现两行，各自可指定不同的接手人）
        for kind, role, current_owner in (
            ("sample", "跟单责任", sample.owner_id),
            ("sample_production", "生产责任", sample.production_owner_id),
        ):
            if current_owner != handover.id:
                continue
            scope[kind].append(
                {
                    "kind": kind,
                    "business_id": sample.id,
                    "label": f"打样单编号 {sample.id}（{role}｜{status_label}，{confirm_label}）",
                    "status": status_label,
                    "blocked_reason": None,
                }
            )

    # ---- 报价单（第九批 §9.4 补：此前整类都不在交接清单里）----
    from app.modules.quote.model import QUOTE_STATUS_LABEL, Quote

    for quote in (
        await session.execute(
            select(Quote).where(
                ~private_draft(Quote), Quote.owner_id == handover.id, Quote.deleted_at.is_(None)
            )
        )
    ).scalars().all():
        scope["quote"].append(
            {
                "kind": "quote",
                "business_id": quote.id,
                "label": quote.quote_no,
                "status": QUOTE_STATUS_LABEL.get(quote.status, quote.status),
                "blocked_reason": None,
            }
        )

    # ---- 订单与草稿 ----
    from app.modules.order.model import OrderDraft, SalesOrder

    for order in (
        await session.execute(
            select(SalesOrder).where(
                SalesOrder.owner_id == handover.id, SalesOrder.status != "cancelled"
            )
        )
    ).scalars().all():
        scope["order"].append(
            {
                "kind": "order",
                "business_id": order.id,
                "label": order.order_no,
                "status": "在途",
                "blocked_reason": None,
            }
        )

    # 订单草稿本身就是 status='draft'（`private_draft(OrderDraft)` 对它恒为真）。
    # 之前套了 `~private_draft(...)`，等于把所有草稿都排除在交接之外：
    # 预览里没有、执行也不迁，离职人的草稿连同生成文件成了没人能接的孤儿。
    for draft in (
        await session.execute(select(OrderDraft).where(OrderDraft.owner_id == handover.id))
    ).scalars().all():
        scope["order_draft"].append(
            {
                "kind": "order_draft",
                "business_id": draft.id,
                "label": f"订单草稿编号 {draft.id}",
                "status": "已转订单" if draft.order_id else "起草中",
                "blocked_reason": None,
            }
        )

    # ---- 企微客户关系 ----
    #
    # ⚠️ 未绑定企微时**必须明说**，不能让查询退化成 `== ""` 静默查空（2026-10-14 审查）。
    # 原写法是 `wecom_userid == (handover.wecom_userid or "")`：离职人没绑企微时，
    # 这个条件查不到任何行**且不报错** —— 交接流程会认为"这个人没有企微客户要转"，
    # 于是企微侧的客户关系根本没被转移，而界面上看起来一切正常。
    # 现实数据里这很常见：`crm_prod` 11 个用户中有 10 个没绑。
    # 同文件另一处（约 1901 行）有正确写法：`if not owner.wecom_userid: return`。
    if not handover.wecom_userid:
        local_warnings.append(
            f"「{handover.name}」还没有绑定企业微信账号，"
            "无法列出企微客户关系（企微侧的客户不会随本次交接转移，请先绑定再交接）"
        )
    if not takeover.wecom_userid:
        local_warnings.append(
            f"接管人「{takeover.name}」还没有绑定企业微信账号，"
            "企微客户关系将无法转接（CRM 侧交接不受影响，企微项会标为跳过）"
        )
    for relation in (
        await session.execute(
            select(WeComFollowRelationship).where(
                WeComFollowRelationship.wecom_userid == (handover.wecom_userid or ""),
                WeComFollowRelationship.status == "active",
            )
        )
    ).scalars().all():
        contact = await session.get(WeComExternalContact, relation.external_contact_id)
        scope["wecom_relation"].append(
            {
                "kind": "wecom_relation",
                "business_id": relation.id,
                "label": (contact.external_userid if contact else None)
                or f"关系编号 {relation.id}",
                "status": "跟进中",
                "blocked_reason": None,
                # 私用字段：执行时要知道对应哪个 CRM 客户，好判断它是否被冻结
                "_crm_customer_id": contact.crm_customer_id if contact else None,
            }
        )

    return scope


async def _move_owner_if_still(
    session: AsyncSession,
    model,
    *,
    business_id: int,
    field: str,
    from_owner_id: int,
    to_owner_id: int,
) -> bool:
    """把一条业务记录的负责人从离职人改成接手人，**只在该字段仍属离职人时才改**。

    返回是否真的改了。

    为什么是"带条件的更新"而不是"先读一眼、再赋值"：后者在并发下会覆盖别人的
    改动（2026-10-07 复验）：一次交接跑到一半，别的同事正好把这一项接走
    （主管重新分配、日常转移、撞单裁定都会），而我们手里那份对象是更早读到的 ——
    直接赋值就等于把人家刚接的活又抢走一次。带上条件之后，PostgreSQL 在
    READ COMMITTED 下拿到行锁会**重新判定条件**，发现"已经不是离职人的了"就跳过。

    ⚠️ `field` 必须是模型上的**真列名**（如 `owner_id`）：本函数用它同时当判据
    与赋值目标，两处用同一个字段，不会错位。
    """
    column = getattr(model, field)
    result = await session.execute(
        update(model)
        .where(model.id == business_id, column == from_owner_id)
        .values({field: to_owner_id})
        .returning(model.id)
    )
    return result.scalars().first() is not None


async def _reassign_generated_docs(
    session: AsyncSession,
    *,
    handover_id: int,
    to_owner_id: int,
    field: str,
    business_id: int,
) -> int:
    """把某个业务对象**生成**的对外单据（`BizDoc`）连同责任交给接手人。

    第九批 §9.4：文件的列表 / 详情 / 下载一律按 `BizDoc.owner_id` 判数据范围
    （`bizdoc/service.py` 的列表过滤 + `bizdoc/router.py` 的 `ensure_in_scope`）。
    交接此前只迁了业务对象本身、**没迁它生成的文件**，于是接手人虽然成了订单 /
    打样单 / 报价单的负责人，打开历史原件仍然 403 —— 而文档要求"交接后按权限
    访问历史原件"。

    两条铁律（照搬订单草稿那段的既有约定）：
    - **只改原本挂在离职人名下的那一批**（`owner_id == handover_id`）：
      中途被在职同事接过去的不动，否则等于把人家的活又抢走一次；
    - 只动 `owner_id`：不碰文件字节、生成快照、创建人、签署信息与历史业绩。

    返回实际改动的张数（供测试与日志使用）。

    实现是**带条件的更新**：`owner_id == handover_id` 直接进 UPDATE 的 WHERE，
    而不是"查出来再逐张赋值" —— 后者在并发下会覆盖同事刚接手的文件
    （同 `_move_owner_if_still` 的说明）。

    `field` 是 BizDoc 上指向该业务对象的字段名（如 `"order_id"`）。
    """
    from app.modules.bizdoc.model import BizDoc

    result = await session.execute(
        update(BizDoc)
        .where(getattr(BizDoc, field) == business_id, BizDoc.owner_id == handover_id)
        .values(owner_id=to_owner_id)
        .returning(BizDoc.id)
    )
    return len(result.scalars().all())


async def preview_transfer(
    session: AsyncSession, *, handover_user_id: int, takeover_user_id: int
) -> dict:
    """交接清单预览（只读）。**执行前先看这个**，逐项确认接手人。

    返回里 `blocked` 是"这次交接动不了"的项（撞单争议冻结），
    `totals` 是各类别的条数。看清单和执行拿到的是同一份数据。
    """
    #: 交接清单的**提示**（不是错误）：例如离职人没绑企微，导致企微客户关系列不出来。
    #: 与 `blocked`（不能交接）语义不同 —— 这些是"清单可能不完整，请先处理"。
    warnings: list[str] = []
    handover = await session.get(User, handover_user_id)
    takeover = await session.get(User, takeover_user_id)
    if handover is None or takeover is None:
        raise AppError(ErrorCode.NOT_FOUND, "交接人或接管人不存在", 404)

    scope = await collect_transfer_scope(
        session, handover=handover, takeover=takeover, warnings=warnings
    )
    sections = []
    totals: dict[str, int] = {}
    blocked: list[dict] = []
    for kind, rows in scope.items():
        # 内部用的关联字段不下发
        clean = [{k: v for k, v in row.items() if not k.startswith("_")} for row in rows]
        totals[kind] = len(clean)
        for row in clean:
            if row["blocked_reason"]:
                blocked.append(row)
        if clean:
            sections.append({"kind": kind, "label": TRANSFER_KIND_LABEL[kind], "items": clean})

    return {
        "handover": {"id": handover.id, "name": handover.name},
        "takeover": {"id": takeover.id, "name": takeover.name},
        "sections": sections,
        "totals": totals,
        "warnings": warnings,
        "total": sum(totals.values()),
        "blocked": blocked,
        # 打样单以前不在清单里，界面上要能看出这次包含了多少
        "sample_count": totals.get("sample", 0),
        "note": (
            "清单与执行读的是同一份数据。撞单争议中的客户会被冻结"
            "（不交接、也不发出企微转接），等主管裁定后单独处理。"
            "只迁移离职人的责任，其他在职同事的待办保留不动。"
            "每一项都可以单独指定接手人，不指定就跟统一接管人。"
        ),
    }


async def transfer_relations(
    session: AsyncSession,
    *,
    user: CurrentUser,
    handover_user_id: int,
    takeover_user_id: int,
    transfer_wecom: bool = True,
    item_assignees: dict[str, int] | None = None,
) -> WeComSyncJob:
    """离职继承：把 handover 名下的一切交给 takeover。

    企微侧：调 `externalcontact/transfer` 交接客户关系（需要外部联系人 secret）。
    CRM 侧按 PRD §8.4 / 文档 :61：
      - 转移「当前负责人」：客户、商机、未完成任务、**未完成打样**、草稿、
        **未取消订单**——接手人必须看得到这些单子，列表是按 `owner_id` 过滤的，
        不动等于交接完没人看得到；
      - 保留：创建人（created_by）、历史跟进、历史报价、审批与审计日志，
        以及 **sales_owner_id（签单归属）**——"交接后保留历史业绩归属"，
        接手人接手的是跟进责任，不是别人已经谈成的业绩；
      - **只迁离职人的责任**（业务方 2026-10-06 定）：客户名下其他在职同事的
        未完成待办原样保留。旧实现把该客户下**所有**负责人的未办事项一起改给
        接手人，等于把在职同事手上的活悄悄挪走了。

    **执行顺序**（返工单 6.7）：先检查、后调外部接口。
    旧实现是"先调企微转接 → 再改 CRM 归属"，而 CRM 那一步可能因为撞单争议
    报错回滚——可**已经发出去的企微转接回滚不了**：客户在微信里看到的服务人员
    已经变了，本地却什么都没留下。现在把所有前置检查放在最前面，
    确认哪些能动、哪些要冻，之后才发外部调用，最后改本地归属。
    """
    job = await start_job(session, job_type="transfer", operator_id=user.id)

    handover = await session.get(User, handover_user_id)
    takeover = await session.get(User, takeover_user_id)
    if handover is None or takeover is None:
        finish_job(job, success=0, fail=1, error="交接人或接管人不存在")
        raise AppError(ErrorCode.NOT_FOUND, "交接人或接管人不存在", 404)
    if handover.id == takeover.id:
        finish_job(job, success=0, fail=1, error="交接人与接管人不能是同一个人")
        raise AppError(ErrorCode.PARAM_ERROR, "交接人与接管人不能是同一个人", 422)
    if takeover.status != "active":
        finish_job(job, success=0, fail=1, error=f"接管人「{takeover.name}」已停用")
        raise AppError(ErrorCode.PARAM_ERROR, f"接管人「{takeover.name}」已停用", 422)

    detail: dict = {
        "handover": handover.name,
        "takeover": takeover.name,
        # 存 id 而不只是名字：重试要按 id 找回这两个账号
        "handover_id": handover.id,
        "takeover_id": takeover.id,
    }

    # 1) 盘点：清单在动手之前就定下来，预览页看到的和这里动的是同一份
    scope = await collect_transfer_scope(session, handover=handover, takeover=takeover)
    frozen_customer_ids = {
        row["business_id"] for row in scope["customer"] if row["blocked_reason"]
    }

    # 1b) **逐项接手人**（业务方 2026-10-06 定："交接清单可以逐项调整"）
    #     默认全部交给 takeover；个别项可以指定别人（比如某个客户本来就该归
    #     另一位同事）。键是 `"{kind}:{business_id}"`，与清单里那一项一一对应。
    overrides: dict[str, int] = {
        key: int(value) for key, value in (item_assignees or {}).items() if value
    }
    assignees: dict[int, User] = {takeover.id: takeover}
    for user_id in set(overrides.values()):
        if user_id in assignees:
            continue
        row_user = await session.get(User, user_id)
        if row_user is None:
            raise AppError(ErrorCode.NOT_FOUND, f"接手人 id={user_id} 不存在", 404)
        if row_user.status != "active":
            raise AppError(
                ErrorCode.PARAM_ERROR,
                f"接手人「{row_user.name}」已停用，不能接收交接",
                422,
            )
        assignees[user_id] = row_user

    def _assignee_of(kind: str, business_id: int) -> User:
        """这一项实际交给谁：逐项指定优先，否则跟统一接手人。"""
        return assignees[overrides.get(f"{kind}:{business_id}", takeover.id)]

    # 客户 id → 该项在逐项结果里的行，便于边执行边更新状态
    items: dict[tuple[str, int], WeComTransferItem] = {}
    for kind, rows in scope.items():
        for row in rows:
            target_user = _assignee_of(kind, row["business_id"])
            item = WeComTransferItem(
                job_id=job.id,
                kind=kind,
                business_id=row["business_id"],
                label=row["label"],
                from_owner_id=handover.id,
                to_owner_id=target_user.id,
                from_owner_name=handover.name,
                # 记**实际**接手人而不是统一那个人：逐项调整过之后，
                # 事后要能看出这一项到底给了谁
                to_owner_name=target_user.name,
                # 企微关系没有"CRM 归属"要改（它本身就是外部系统的记录），
                # CRM 侧直接记"不涉及"而不是"待处理" —— 否则它会一直挂在
                # "未完成"清单里，重试也会白跑一趟。
                crm_status="not_applicable" if kind == "wecom_relation" else "pending",
                # 首份底账就固定“不转企微”的选择：中断后重试不能把它当待转接项。
                wecom_status=(
                    ("pending" if transfer_wecom else "skipped")
                    if kind == "wecom_relation" else "not_applicable"
                ),
                wecom_error=(
                    "本次未要求转接企微关系"
                    if kind == "wecom_relation" and not transfer_wecom else None
                ),
                attempts=0,
            )
            session.add(item)
            items[(kind, row["business_id"])] = item
    await session.flush()
    detail["item_assignees"] = {
        key: assignees[value].name for key, value in overrides.items()
    }

    def _mark_crm(kind: str, business_id: int, status: str, error: str | None = None) -> None:
        """就地更新某一项的 CRM 侧结果（不存在就忽略，不让记录影响主流程）。"""
        item = items.get((kind, business_id))
        if item is None:
            return
        item.crm_status = status
        item.crm_error = error
        item.attempts = (item.attempts or 0) + 1
        item.updated_at = datetime.now(UTC)

    def _mark_wecom(kind: str, business_id: int, status: str, error: str | None = None) -> None:
        item = items.get((kind, business_id))
        if item is None:
            return
        item.wecom_status = status
        item.wecom_error = error
        item.attempts = (item.attempts or 0) + 1
        item.updated_at = datetime.now(UTC)

    # 冻结的客户：CRM 侧明确标成 frozen（不留成"待处理"，否则重试会一直捞它）
    for row in scope["customer"]:
        if row["blocked_reason"]:
            _mark_crm("customer", row["business_id"], "frozen", row["blocked_reason"])

    # ⚠️ **外部调用之前先把底账落库**（第六批审查第 2 条）。
    #
    # 此前全流程只在路由最后 commit 一次。企微转接是外部调用、发出去撤不回来，
    # 而它成功之后只要后续任何一步抛错（客户出现新争议、本地更新失败、
    # 审计写入失败），`get_db` 就会整体回滚 —— 结果是：
    # **企微那边已经换了服务人员，本地却连一条任务记录都没留下**，
    # 事后查不到发生过什么，想接着处理也没有依据。
    #
    # 这里先提交一次，把「交接任务 + 盘点清单 + 逐项执行计划」固定下来。
    # 之后无论成败，这次交接都有账可查，没办完的项留在 pending/failed 可继续重试。
    #
    # 注意：不能拖到函数末尾再提交 —— transfer_relations 后面还有一大段
    # CRM 变更（客户/商机/任务/打样/草稿/订单），那些才是容易出错的环节。
    # 重试依赖双方账号；必须随底账一起保存，不能等整次执行完成才写 detail。
    job.detail = dict(detail)
    await session.commit()

    # 2) 企微客户关系 —— **只转没被冻结的客户**
    #    这一步是外部调用，发出去就撤不回来，所以放在所有本地检查之后，
    #    并严格按第 1 步算出来的冻结清单过滤：争议客户的客户关系不动。
    if transfer_wecom:
        api = wecom_client.get_client()
        moved = 0
        failed = 0
        for row in scope["wecom_relation"]:
            relation_id = row["business_id"]
            relation = await session.get(WeComFollowRelationship, relation_id)
            contact = (
                await session.get(WeComExternalContact, relation.external_contact_id)
                if relation is not None
                else None
            )
            if relation is None or contact is None:
                _mark_wecom("wecom_relation", relation_id, "skipped", "跟进关系已不存在")
                continue
            if row.get("_crm_customer_id") in frozen_customer_ids:
                _mark_wecom(
                    "wecom_relation",
                    relation_id,
                    "skipped",
                    "对应客户处于撞单争议中，未发出转接",
                )
                continue
            # 这条关系交给谁 —— 可能是逐项指定过的别人，不一定是最初那个接管人
            relation_item = items[("wecom_relation", relation_id)]
            relation_owner = assignees.get(relation_item.to_owner_id) or takeover
            if not relation_owner.wecom_userid:
                _mark_wecom(
                    "wecom_relation", relation_id, "skipped",
                    f"接手人「{relation_owner.name}」未绑定企微，本次不发出转接",
                )
                continue
            try:
                await api.transfer_customer(
                    external_userid=contact.external_userid,
                    handover_userid=handover.wecom_userid or "",
                    takeover_userid=relation_owner.wecom_userid,
                )
            except Exception as error:
                failed += 1
                # 失败原因**整条存下来**（原来截断到 10 条并挤进 JSON，
                # 存进去的那一份本身就是残的，事后想补查都查不到）
                _mark_wecom("wecom_relation", relation_id, "failed", wecom_client.safe_error_text(error)[:500])
                continue
            relation.status = "transferred"
            moved += 1
            _mark_wecom("wecom_relation", relation_id, "transferred")
            # 接手人名下补一条跟进关系 —— 与重试**共用同一段逻辑**，
            # 幂等（已存在就不插），这样"重试成功"和"首次成功"结果一致
            await _ensure_takeover_relation(
                session, contact=contact, owner=relation_owner
            )
        detail["wecom_relations"] = moved
        detail["wecom_failed"] = failed
    else:
        for row in scope["wecom_relation"]:
            _mark_wecom(
                "wecom_relation", row["business_id"], "skipped", "本次未要求转接企微关系"
            )
        detail["wecom_relations"] = 0
        detail["wecom_failed"] = 0

    # 企微侧目前已发生的转接**再落一次库**：外部事实不可回滚，
    # 不能因为后面 CRM 那几步出错就把它跟着抹掉（第六批审查第 2 条）。
    # 失败/跳过项也在这里定稿，重试时只捞没办完的，不会重发已转出去的。
    await session.commit()

    # 3) CRM 客户负责人（冻结的原样留着，等主管裁定）
    #
    # **逐项判"现在还是不是离职人的"**（第九批复审 P1，2026-10-07）：交接跑到这里
    # 之前，同事完全可能已经把这个客户接走了（主管重新分配、日常转移、撞单裁定
    # 都会）。此时必须**保留同事的归属**、把这一项记成"跳过"，而不是照旧改成
    # 接管人 —— 那等于把人家刚接的活又抢走一次，还留下一条错误的归属历史。
    #
    # 判据在 `customer_service.transfer_customer` 的**客户行锁之内**（核验与变更
    # 同一事务、同一把锁，见那边的注释）；这里只负责把"已不在交接范围内"翻译成
    # 逐项状态。因为服务在**写入之前**就报错退出，这次客户转移附带的归属历史与
    # 待办迁移都没有发生，单据搬运也不会跑到（`move_documents=False`）。
    customer_ids = [
        row["business_id"] for row in scope["customer"] if not row["blocked_reason"]
    ]
    customers_moved = 0
    customers_skipped = 0
    for customer_id in customer_ids:
        customer = await session.get(Customer, customer_id)
        if customer is None:
            _mark_crm("customer", customer_id, "skipped", "客户已不存在")
            customers_skipped += 1
            continue
        owner = items[("customer", customer_id)].to_owner_id
        owner_name = items[("customer", customer_id)].to_owner_name
        try:
            await customer_service.transfer_customer(
                session, user, customer, owner,
                f"离职继承：{handover.name} → {owner_name}",
                # 离职交接是**系统自动改派**：撞单争议未结案时冻结，
                # 否则一次交接就把争议客户的归属改成了既成事实（文档 §11.5 :279）
                automatic=True,
                # **只迁离职人的待办**：客户名下在职同事的活留着（业务方 2026-10-06 定）；
                # 它同时也是"这一项现在是否仍属离职人"的判据（第九批复审 P1）
                only_from_owner_id=handover.id,
                # 单据**不在这里搬**：离职交接支持逐项指定接手人（打样的跟单责任与
                # 生产责任可以分别给两个人），单据由本函数下面那套逐项搬运处理。
                # 这里若也整批搬一遍，会先按"客户接手人"改一轮、再被逐项指派覆盖，
                # 而且 job 的逐项状态会全变成"跳过：负责人已改，不再是离职人"。
                move_documents=False,
            )
        except AppError as error:
            # 只认"这一项已经不在交接范围内了"这一种冲突（40902）；别的错照旧往外抛
            if error.code != ErrorCode.VERSION_CONFLICT:
                raise
            # 分清两种情况（第九批复审收尾，2026-10-07）：被同事接手 vs 被放回公海。
            # 两者都是"别人先动了这一项、交接主动让开"，但排查时要能一眼分辨。
            #
            # `customer` 就是 `transfer_customer` 在客户行锁内用 `populate_existing`
            # 刷新过的**同一个对象**（同会话 + 同主键，那边注释写过），而报冲突发生在
            # 任何写入之前、也没有 rollback —— 所以这里读到的是锁内的最新归属：
            # 为空就是被放回了公海。
            _mark_crm(
                "customer",
                customer_id,
                "skipped",
                "客户已回到公海" if customer.pool_status == "public" else "客户已由其他同事接手",
            )
            customers_skipped += 1
            continue
        _mark_crm("customer", customer_id, "moved")
        customers_moved += 1
    # 汇总按**实际执行结果**记（第九批复审 P1）：`customers` 是真正交接成功的数，
    # 被同事接走/客户已不存在的记在 `customers_skipped`，撞单冻结的记 frozen。
    # 三者相加 = 本次盘点到的（未冻结）客户数，页面口径才对得上。
    # 与重试那段重算出来的 `customers`（按 `crm_status == "moved"` 数）同一口径。
    detail["customers"] = customers_moved
    detail["customers_skipped"] = customers_skipped
    detail["customers_frozen"] = len(frozen_customer_ids)
    # 跟进人按客户逐项替换（转交时先加接手人再移除离职人）；
    # 冻结/跳过的客户保留离职人的跟进关系，不再统一清空。
    detail["followers_removed"] = 0

    # 4) 商机负责人（只动 owner_id，created_by 保持原样）
    for row in scope["opportunity"]:
        opportunity = await session.get(Opportunity, row["business_id"])
        if opportunity is None or opportunity.deleted_at is not None:
            _mark_crm("opportunity", row["business_id"], "skipped", "商机已不存在")
            continue
        if not await _move_owner_if_still(
            session,
            Opportunity,
            business_id=opportunity.id,
            field="owner_id",
            from_owner_id=handover.id,
            to_owner_id=items[("opportunity", row["business_id"])].to_owner_id,
        ):
            _mark_crm(
                "opportunity", row["business_id"], "skipped", "商机负责人已改，不再是离职人"
            )
            continue
        _mark_crm("opportunity", row["business_id"], "moved")
    detail["opportunities"] = len(scope["opportunity"])

    # 5) 未完成任务（`status in OPEN_TASK_STATUS` 已在盘点时过滤）
    for row in scope["task"]:
        task = await session.get(Task, row["business_id"])
        if task is None:
            _mark_crm("task", row["business_id"], "skipped", "任务已不存在")
            continue
        if not await _move_owner_if_still(
            session,
            Task,
            business_id=task.id,
            field="owner_id",
            from_owner_id=handover.id,
            to_owner_id=items[("task", row["business_id"])].to_owner_id,
        ):
            _mark_crm(
                "task", row["business_id"], "skipped", "任务负责人已改，不再是离职人"
            )
            continue
        _mark_crm("task", row["business_id"], "moved")
    detail["tasks"] = len(scope["task"])

    # 6) 打样单 —— **两个责任字段分别迁**（第六批审查第 4 条）
    #    跟单责任决定列表/详情的可见性；生产责任是车间照谁的单做的依据。
    #    产品、图纸、制作依据、确认记录都不动。
    #    每一项**只在这个字段当前确实还挂在离职人名下时才改**：中途被主管
    #    改成别人了就不能再动，否则等于把别人刚接的活又抢走一次。
    for row in scope["sample"]:
        sample = await session.get(SampleRequest, row["business_id"])
        if sample is None:
            _mark_crm("sample", row["business_id"], "skipped", "打样单已不存在")
            continue
        sample_owner = items[("sample", row["business_id"])].to_owner_id
        # 带条件的更新：负责人**仍是离职人**才改。并发被别人接走就跳过 ——
        # 而且它的生成文件也不动（文件跟着跟单责任走，见下面那句注释）
        if not await _move_owner_if_still(
            session,
            SampleRequest,
            business_id=sample.id,
            field="owner_id",
            from_owner_id=handover.id,
            to_owner_id=sample_owner,
        ):
            _mark_crm(
                "sample", row["business_id"], "skipped", "跟单责任人已改，不再是离职人"
            )
            continue
        # 打样单**生成**的对外单据（图纸、确认单等）跟着跟单责任走（第九批 §9.4）：
        # 不迁的话，接手人点开历史原件会被 403 挡在外面。
        await _reassign_generated_docs(
            session,
            handover_id=handover.id,
            to_owner_id=sample_owner,
            field="sample_request_id",
            business_id=sample.id,
        )
        _mark_crm("sample", row["business_id"], "moved")
    detail["samples"] = len(scope["sample"])

    # 6b) 打样的**生产责任**（`production_owner_id`）：与跟单分开迁，
    #     接手人也可以是另一个人（跟单给业务、生产给车间主管）
    for row in scope["sample_production"]:
        sample = await session.get(SampleRequest, row["business_id"])
        if sample is None:
            _mark_crm(
                "sample_production", row["business_id"], "skipped", "打样单已不存在"
            )
            continue
        if not await _move_owner_if_still(
            session,
            SampleRequest,
            business_id=sample.id,
            field="production_owner_id",
            from_owner_id=handover.id,
            to_owner_id=items[("sample_production", row["business_id"])].to_owner_id,
        ):
            _mark_crm(
                "sample_production",
                row["business_id"],
                "skipped",
                "生产责任人已改，不再是离职人",
            )
            continue
        _mark_crm("sample_production", row["business_id"], "moved")
    detail["sample_production"] = len(scope["sample_production"])

    # 6c) 报价单 + 它生成的报价档案（第九批 §9.4）
    #     报价单此前**不在清单里**：离职人名下的报价没人接（接手人在报价列表里
    #     看不到），它生成的报价档案更是谁也打不开（文件按 BizDoc.owner_id 判）。
    from app.modules.quote.model import Quote

    for row in scope["quote"]:
        quote = await session.get(Quote, row["business_id"])
        if quote is None:
            _mark_crm("quote", row["business_id"], "skipped", "报价单已不存在")
            continue
        quote_owner = items[("quote", row["business_id"])].to_owner_id
        if not await _move_owner_if_still(
            session,
            Quote,
            business_id=quote.id,
            field="owner_id",
            from_owner_id=handover.id,
            to_owner_id=quote_owner,
        ):
            _mark_crm(
                "quote", row["business_id"], "skipped", "报价负责人已改，不再是离职人"
            )
            continue
        await _reassign_generated_docs(
            session,
            handover_id=handover.id,
            to_owner_id=quote_owner,
            field="quote_id",
            business_id=quote.id,
        )
        _mark_crm("quote", row["business_id"], "moved")
    detail["quotes"] = len(scope["quote"])

    # 7) 订单草稿 + 它生成的对外单据
    from app.modules.order.model import OrderDraft, SalesOrder

    for row in scope["order_draft"]:
        draft = await session.get(OrderDraft, row["business_id"])
        if draft is None:
            _mark_crm("order_draft", row["business_id"], "skipped", "草稿已不存在")
            continue
        owner = items[("order_draft", row["business_id"])].to_owner_id
        if not await _move_owner_if_still(
            session,
            OrderDraft,
            business_id=draft.id,
            field="owner_id",
            from_owner_id=handover.id,
            to_owner_id=owner,
        ):
            _mark_crm(
                "order_draft", row["business_id"], "skipped", "草稿负责人已改，不再是离职人"
            )
            continue
        # 草稿生成的对外单据：**只改原本挂在离职人名下的**（第六批审查第 4 条：
        # 此前是无条件全改给接手人，在职同事负责的单据责任会被一起改走）。
        # 与其它几处共用 `_reassign_generated_docs` —— 那里的判据也是带条件的更新。
        await _reassign_generated_docs(
            session,
            handover_id=handover.id,
            to_owner_id=owner,
            field="order_draft_id",
            business_id=draft.id,
        )
        _mark_crm("order_draft", row["business_id"], "moved")
    detail["order_drafts"] = len(scope["order_draft"])

    # 8) 订单当前负责人（文档 :61「逐项分配接手人」）。
    #    只动 owner_id：接手人要能看到并跟进这些订单（订单列表按 owner_id
    #    过滤，不动等于交接完没人看得到）；sales_owner_id 保持原样，
    #    这些单的业绩仍算签单的人——"交接后保留历史业绩归属"。
    for row in scope["order"]:
        order = await session.get(SalesOrder, row["business_id"])
        if order is None:
            _mark_crm("order", row["business_id"], "skipped", "订单已不存在")
            continue
        order_owner = items[("order", row["business_id"])].to_owner_id
        # 带条件的更新：只有负责人**仍是离职人**才改。此前这里**没核对**就直接赋值，
        # 交接跑到一半被别人接走的订单会被悄悄覆盖回接手人（同批复验的一致口径）。
        if not await _move_owner_if_still(
            session,
            SalesOrder,
            business_id=order.id,
            field="owner_id",
            from_owner_id=handover.id,
            to_owner_id=order_owner,
        ):
            _mark_crm("order", row["business_id"], "skipped", "订单负责人已改，不再是离职人")
            continue
        # 正式订单**生成**的对外单据（下单文件、合同生成稿）同样跟着走
        # （第九批 §9.4）：交接前生成的旧原件，接手人也要能按权限打开。
        await _reassign_generated_docs(
            session,
            handover_id=handover.id,
            to_owner_id=order_owner,
            field="order_id",
            business_id=order.id,
        )
        _mark_crm("order", row["business_id"], "moved")
    detail["orders"] = len(scope["order"])

    # 9) 汇总（返工单 6.7：两侧结果分开算，失败明细完整保存不再截断）
    crm_moved = sum(1 for i in items.values() if i.crm_status == "moved")
    crm_failed = sum(1 for i in items.values() if i.crm_status == "failed")
    wecom_transferred = sum(1 for i in items.values() if i.wecom_status == "transferred")
    wecom_failed = sum(1 for i in items.values() if i.wecom_status == "failed")
    frozen = sum(1 for i in items.values() if i.crm_status == "frozen")
    #: 还没办完的项：任一侧处于未完成状态。重试只挑这些。
    #: `frozen` 不算（它是"现在不能做"，要等裁定后重新发起，不是原地重试）。
    pending_items = [
        item
        for item in items.values()
        if item.crm_status in CRM_OPEN_STATUSES or item.wecom_status in WECOM_OPEN_STATUSES
    ]
    failure_messages = [
        f"{TRANSFER_KIND_LABEL.get(item.kind, item.kind)}「{item.label}」："
        f"{item.crm_error or item.wecom_error}"
        for item in items.values()
        if item.crm_status == "failed" or item.wecom_status == "failed"
    ]

    detail.update(
        {
            "crm_moved": crm_moved,
            "crm_failed": crm_failed,
            "wecom_transferred": wecom_transferred,
            "wecom_failed": wecom_failed,
            "frozen": frozen,
            "items_total": len(items),
            "pending_items": len(pending_items),
            # 失败明细**完整**列出：12 条就报 12 条
            "failures": failure_messages,
            "failures_count": len(failure_messages),
        }
    )

    finish_job(
        job,
        success=crm_moved + wecom_transferred,
        # 这里以前是 `len(detail["wecom_failures"])`，而那个列表**在存的时候就
        # 截断成 10 条了** —— 失败 12 条，报表上只数出 10 条，明细还少 2 条。
        fail=len(failure_messages),
        error="；".join(failure_messages[:5]) or None,
        detail=detail,
    )
    return job


# ---- 交接结果查询与重试（API §10）------------------------------------------


async def list_transfer_items(
    session: AsyncSession, *, job_id: int, page: int = 1, page_size: int = 20,
    kind: str | None = None, pending_only: bool = False,
    crm_status: str | None = None,
) -> tuple[list[dict], int]:
    """某次交接的**逐项结果**，真分页。

    界面据此显示"哪些成了、哪些没成、为什么"，失败 12 条就是 12 条，
    可以一页页翻完（原来失败明细在存储阶段就被截断，翻都翻不到）。
    """
    from sqlalchemy import func as _func

    job = await session.get(WeComSyncJob, job_id)
    if job is None or job.job_type != "transfer":
        raise AppError(ErrorCode.NOT_FOUND, "继承任务不存在", 404)

    conditions = [WeComTransferItem.job_id == job_id]
    if kind:
        conditions.append(WeComTransferItem.kind == kind)
    if crm_status:
        # 按 CRM 侧逐项状态过滤（界面用它单独把"跳过"的项拉出来看）
        conditions.append(WeComTransferItem.crm_status == crm_status)
    if pending_only:
        conditions.append(
            or_(
                WeComTransferItem.crm_status.in_(CRM_OPEN_STATUSES),
                WeComTransferItem.wecom_status.in_(WECOM_OPEN_STATUSES),
            )
        )

    total = (
        await session.execute(
            select(_func.count(WeComTransferItem.id)).where(*conditions)
        )
    ).scalar_one()
    rows = (
        await session.execute(
            select(WeComTransferItem)
            .where(*conditions)
            .order_by(WeComTransferItem.kind, WeComTransferItem.id)
            .offset(max(0, (page - 1) * page_size))
            .limit(page_size)
        )
    ).scalars().all()
    return [serialize_transfer_item(row) for row in rows], int(total)


def serialize_transfer_item(item: WeComTransferItem) -> dict:
    from app.modules.wecom.model import (
        TRANSFER_CRM_STATUS_LABEL,
        TRANSFER_SKIP_TAKEN_REASONS,
        TRANSFER_WECOM_STATUS_LABEL,
    )

    # "被同事先动了所以跳过"单独给前端一个标记（第九批复审 P1 收尾）：
    # 它和"客户已不存在"这类真·无需处理不是一回事，界面上要能分辨、
    # 也要能单独列出来 —— 否则那笔被跳过的客户只留在一句结果提示里，
    # 操作者根本不知道是哪几个客户留在了别人名下。
    taken = (
        item.crm_status == "skipped"
        and (item.crm_error or "") in TRANSFER_SKIP_TAKEN_REASONS
    )

    return {
        "id": item.id,
        "job_id": item.job_id,
        "kind": item.kind,
        "kind_label": TRANSFER_KIND_LABEL.get(item.kind, item.kind),
        "business_id": item.business_id,
        "label": item.label,
        "from_owner_id": item.from_owner_id,
        "from_owner_name": item.from_owner_name,
        "to_owner_id": item.to_owner_id,
        "to_owner_name": item.to_owner_name,
        "crm_status": item.crm_status,
        "crm_status_label": TRANSFER_CRM_STATUS_LABEL.get(item.crm_status, item.crm_status),
        "crm_error": item.crm_error,
        # 这一项是"被同事先动了、交接让开"，不是"本来就不用管"
        "crm_taken": taken,
        "wecom_status": item.wecom_status,
        "wecom_status_label": TRANSFER_WECOM_STATUS_LABEL.get(
            item.wecom_status, item.wecom_status
        ),
        "wecom_error": item.wecom_error,
        "attempts": item.attempts,
        "updated_at": item.updated_at.isoformat() if item.updated_at else None,
    }


async def retry_transfer(
    session: AsyncSession, *, user: CurrentUser, job_id: int
) -> dict:
    """按**逐项状态**重试没办完的项，已完成的一律不碰。

    为什么要按项重试而不是整体重跑：企微的转接是外部调用，
    把已经转出去的关系再发一遍，企微那边会当成重复操作报错，
    运营看到一堆莫名其妙的失败。这里只捞 `pending`/`failed` 的项。
    """
    # **加行锁**（第六批审查第 3 条）：两个并发重试会在这里串行，后到的那个
    # 读到的是前一个处理完的状态，不会把同一项重复处理两遍。
    # `populate_existing` 必须加：本项目 `expire_on_commit=False`，路由如果先
    # 读过这个 job，不加这句拿回来的还是内存里的旧对象，锁就白加了。
    job = (
        await session.execute(
            select(WeComSyncJob)
            .where(WeComSyncJob.id == job_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalars().first()
    if job is None or job.job_type != "transfer":
        raise AppError(ErrorCode.NOT_FOUND, "继承任务不存在", 404)

    detail = job.detail or {}
    handover = await session.get(User, detail.get("handover_id") or 0)
    takeover = await session.get(User, detail.get("takeover_id") or 0)
    if handover is None or takeover is None:
        raise AppError(
            ErrorCode.PARAM_ERROR,
            "这一版之前的交接记录里没有留存双方账号，无法自动重试。请重新发起一次交接（系统只处理未完成的项）",
            422,
        )

    # 逐项也加锁：防止并发的第二个重试把同一项重复处理（同上）
    rows = (
        await session.execute(
            select(WeComTransferItem)
            .where(WeComTransferItem.job_id == job_id)
            .with_for_update()
        )
    ).scalars().all()
    retried = 0

    for item in rows:
        crm_open = item.crm_status in CRM_OPEN_STATUSES
        wecom_open = item.wecom_status in WECOM_OPEN_STATUSES
        if not (crm_open or wecom_open):
            continue
        retried += 1
        # ---- CRM 侧：归属还没改过去 ----
        if crm_open and item.business_id is not None:
            try:
                moved = await _retry_move_crm(
                    session, item=item, handover=handover, takeover=takeover
                )
            except AppError as error:
                item.crm_status = "failed"
                item.crm_error = error.message
            else:
                item.crm_status = "moved" if moved else "skipped"
                item.crm_error = None
            item.attempts = (item.attempts or 0) + 1
            item.updated_at = datetime.now(UTC)

        # ---- 企微侧：关系还没转出去 ----
        if wecom_open and item.kind == "wecom_relation" and item.business_id is not None:
            await _retry_move_wecom(
                session, item=item, handover=handover, takeover=takeover
            )
            item.attempts = (item.attempts or 0) + 1
            item.updated_at = datetime.now(UTC)

    await session.flush()
    remaining = (
        await session.execute(
            select(WeComTransferItem).where(
                WeComTransferItem.job_id == job_id,
                or_(
                    WeComTransferItem.crm_status.in_(CRM_OPEN_STATUSES),
                    WeComTransferItem.wecom_status.in_(WECOM_OPEN_STATUSES),
                ),
            )
        )
    ).scalars().all()

    # **重算任务汇总**（第六批审查第 11 条）：此前重试只改逐项状态，不动任务上的
    # 成功数/失败数/状态和分类明细 —— 于是页面会一边显示"还剩 0 项"、
    # 一边还挂着旧的"失败若干项"，两边对不上。
    # 按逐项的**最终状态**重新汇总；历史痕迹（attempts、失败原因、已办成的项）
    # 都原样留在 items 里，不做清理。
    all_items = (
        await session.execute(
            select(WeComTransferItem).where(WeComTransferItem.job_id == job_id)
        )
    ).scalars().all()
    crm_moved = sum(1 for i in all_items if i.crm_status == "moved")
    crm_failed = sum(1 for i in all_items if i.crm_status == "failed")
    crm_frozen = sum(1 for i in all_items if i.crm_status == "frozen")
    wecom_done = sum(1 for i in all_items if i.wecom_status == "transferred")
    wecom_failed = sum(1 for i in all_items if i.wecom_status == "failed")
    kind_counts: dict[str, int] = {}
    for i in all_items:
        if i.crm_status == "moved":
            kind_counts[i.kind] = kind_counts.get(i.kind, 0) + 1

    still_open = len(remaining)
    fail_total = crm_failed + wecom_failed
    # 有"没失败但也没办成"的项（接手人没登记企微号、被冻结等）时，
    # 一样算没做完 —— 否则页面会显示"已全部完成"，和实际对不上
    fail_total = max(fail_total, still_open)

    detail = dict(job.detail or {})
    detail["followers_removed"] = 0  # 跟进人按客户逐项替换，不再统一清理
    detail.update(
        {
            "customers": kind_counts.get("customer", 0),
            # 跳过数也要跟着重算：它是首次执行写下的旧值，重试可能又判掉一两项
            # （第九批复审 P1 的并发跳过），不重算页面就会挂着过期数字。
            "customers_skipped": sum(
                1 for i in all_items
                if i.kind == "customer" and i.crm_status == "skipped"
            ),
            "customers_frozen": crm_frozen,
            "opportunities": kind_counts.get("opportunity", 0),
            "tasks": kind_counts.get("task", 0),
            "samples": kind_counts.get("sample", 0),
            "orders": kind_counts.get("order", 0),
            "order_drafts": kind_counts.get("order_draft", 0),
            "wecom_relations": wecom_done,
            "wecom_failed": wecom_failed,
            "remaining": still_open,
        }
    )
    finish_job(
        job,
        success=crm_moved + wecom_done,
        fail=fail_total,
        detail=detail,
    )
    await session.flush()

    return {
        "job_id": job_id,
        "retried": retried,
        "remaining": still_open,
        "succeeded": crm_moved + wecom_done,
        "failed": fail_total,
    }


async def _lock_business_row(session: AsyncSession, model, row_id: int):
    """按 id 锁住一条**实际业务记录**并返回库里的最新值（R10(b)，2026-10-06 修）。

    重试此前只锁了交接任务（`wecom_sync_jobs`）和逐项结果（`wecom_transfer_items`），
    那两张表**挡不住"别人同时在任务/订单模块里改派"** —— 那些代码路径根本不碰
    这两张表，锁了等于没锁。锁住业务行之后，重试走到这里读到的才是真正的
    当前责任人，下面 `_conflict` 的判据也才有了意义。

    `populate_existing=True` 不能省：本项目 session 是 `expire_on_commit=False`，
    不加这句拿回来的可能是 identity map 里的旧对象（这个坑在案例那边踩过）。
    """
    return (
        await session.execute(
            select(model)
            .where(model.id == row_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalars().first()


async def _retry_move_crm(
    session: AsyncSession, *, item: WeComTransferItem, handover: User, takeover: User
) -> bool:
    """重试某一项的 CRM 归属变更。返回是否真的改了。

    **每一项都先核对"现在归谁"**（第六批审查第 3 条）：重试可能发生在几天后，
    这期间这一项可能已经被合法交给了另一位在职同事（主管重新分配过）。
    此前重试是直接 `row.owner_id = owner` 无条件覆盖 —— 等于把别人刚接手的活
    又抢走一次。现在只要责任人已经不是离职人，就报冲突并跳过，不覆盖。
    """
    from app.modules.order.model import OrderDraft, SalesOrder
    from app.modules.quote.model import Quote

    def _conflict(label: str, detail: str = "可能已被重新分配") -> AppError:
        return AppError(
            ErrorCode.VERSION_CONFLICT,
            f"{label}当前的负责人已经不是「{handover.name}」，"
            f"不在这次交接范围内了（{detail}）。"
            "请重新发起交接，不要直接覆盖",
            409,
        )

    # 每一项都按**它自己被记下的**接手人走：清单里可能逐项调整过，
    # 重试时不能一律丢给最初那个接管人
    owner = item.to_owner_id
    if owner is None:
        return False
    # **接手人必须存在且在职**（R10(a)，2026-10-06 修）：首次执行时校验过，但重试
    # 可能发生在几天之后，那时接手人已经停用。此前只有客户类（走 transfer_customer，
    # 它自己会拦）和企微关系类是安全的 —— 待办/商机/打样/订单/订单草稿这 5 类
    # 会把活**直接转给一个已停用的人**，转完还没人发现。
    owner_user = await session.get(User, owner)
    if owner_user is None:
        raise AppError(ErrorCode.NOT_FOUND, f"接手人 id={owner} 不存在", 404)
    if owner_user.status != "active":
        raise AppError(
            ErrorCode.PARAM_ERROR,
            f"接手人「{owner_user.name}」已停用，不能接收交接",
            422,
        )
    if item.kind == "customer":
        customer = await _lock_business_row(session, Customer, item.business_id)
        if customer is None or customer.deleted_at is not None:
            return False
        from app.modules.customer.followers import is_follower

        if not await is_follower(session, customer.id, handover.id):
            # 离职人已不是这个客户的跟进人（可能已被主管重新分配或移除）：
            # 交接不再覆盖，避免把别人刚接手的客户又抢走。
            raise _conflict(f"客户「{customer.name}」", "可能已被重新分配")
        await customer_service.transfer_customer(
            session, _system_user(handover), customer, owner,
            f"离职继承重试：{handover.name} → {item.to_owner_name or ''}",
            automatic=True,
            only_from_owner_id=handover.id,
            # 同上：单据由离职交接的逐项搬运处理，不在这里整批搬
            move_documents=False,
        )
        return True
    if item.kind == "opportunity":
        row = await _lock_business_row(session, Opportunity, item.business_id)
        if row is None or row.deleted_at is not None:
            return False
        if row.owner_id != handover.id:
            raise _conflict(f"商机「{row.title}」", "已被清空负责人" if row.owner_id is None else "可能已被重新分配")
        row.owner_id = owner
        return True
    if item.kind == "task":
        row = await _lock_business_row(session, Task, item.business_id)
        if row is None:
            return False
        if row.owner_id != handover.id:
            raise _conflict(f"任务「{row.title}」", "已被清空负责人" if row.owner_id is None else "可能已被重新分配")
        row.owner_id = owner
        return True
    if item.kind == "sample":
        row = await _lock_business_row(session, SampleRequest, item.business_id)
        if row is None:
            return False
        if row.owner_id != handover.id:
            raise _conflict(f"打样单编号 {row.id} 的跟单责任", "已被清空负责人" if row.owner_id is None else "可能已被重新分配")
        row.owner_id = owner
        # 打样生成的对外单据跟着跟单责任走（与首次执行同一规则，第九批 §9.4）
        await _reassign_generated_docs(
            session,
            handover_id=handover.id,
            to_owner_id=owner,
            field="sample_request_id",
            business_id=row.id,
        )
        return True
    if item.kind == "sample_production":
        row = await _lock_business_row(session, SampleRequest, item.business_id)
        if row is None:
            return False
        if row.production_owner_id != handover.id:
            raise _conflict(f"打样单编号 {row.id} 的生产责任", "已被清空负责人" if row.production_owner_id is None else "可能已被重新分配")
        row.production_owner_id = owner
        return True
    if item.kind == "order":
        row = await _lock_business_row(session, SalesOrder, item.business_id)
        if row is None:
            return False
        if row.owner_id != handover.id:
            raise _conflict(f"订单「{row.order_no}」", "已被清空负责人" if row.owner_id is None else "可能已被重新分配")
        row.owner_id = owner
        # 订单生成的对外单据跟着走（与首次执行同一规则，第九批 §9.4）
        await _reassign_generated_docs(
            session,
            handover_id=handover.id,
            to_owner_id=owner,
            field="order_id",
            business_id=row.id,
        )
        return True
    if item.kind == "quote":
        # 报价单（第九批 §9.4 新增的交接类别）
        row = await _lock_business_row(session, Quote, item.business_id)
        if row is None or row.deleted_at is not None:
            return False
        if row.owner_id != handover.id:
            raise _conflict(f"报价单「{row.quote_no}」", "已被清空负责人" if row.owner_id is None else "可能已被重新分配")
        row.owner_id = owner
        await _reassign_generated_docs(
            session,
            handover_id=handover.id,
            to_owner_id=owner,
            field="quote_id",
            business_id=row.id,
        )
        return True
    if item.kind == "order_draft":
        row = await _lock_business_row(session, OrderDraft, item.business_id)
        if row is None:
            return False
        if row.owner_id != handover.id:
            raise _conflict(f"订单草稿编号 {row.id}", "已被清空负责人" if row.owner_id is None else "可能已被重新分配")
        row.owner_id = owner
        # 关联的对外单据：**与首次执行同一条规则** —— 只改原负责人是离职人的，
        # 在职同事负责的单据保留（第六批审查第 4 条）
        await _reassign_generated_docs(
            session,
            handover_id=handover.id,
            to_owner_id=owner,
            field="order_draft_id",
            business_id=row.id,
        )
        return True
    return False


async def _retry_move_wecom(
    session: AsyncSession, *, item: WeComTransferItem, handover: User, takeover: User
) -> bool:
    """重试某一条企微客户关系的转接。已转过的不会再转（调用方按状态筛选）。"""
    relation = await session.get(WeComFollowRelationship, item.business_id)
    if relation is None:
        item.wecom_status = "skipped"
        item.wecom_error = "跟进关系已不存在"
        return False
    if relation.status == "transferred":
        # 上一次其实转成功了、只是没来得及落状态：补上状态，不再发一次调用
        item.wecom_status = "transferred"
        item.wecom_error = None
        return True
    contact = await session.get(WeComExternalContact, relation.external_contact_id)
    if contact is None:
        item.wecom_status = "skipped"
        item.wecom_error = "外部联系人已不存在"
        return False
    # 客户**新增了撞单争议** → 本次重试也冻结（与首次执行同口径，第 3 条）。
    # 首次执行会跳过争议客户的关系转接，重试此前不查，等于给争议客户留了后门。
    if contact.crm_customer_id is not None:
        from app.modules.customer import duplicates as dup_service

        if await dup_service.is_disputed(session, contact.crm_customer_id):
            item.wecom_status = "failed"
            item.wecom_error = "对应客户处于撞单争议中，重试已冻结，等主管裁定后再处理"
            return False
    # 这条关系交给谁：按该项记下的接手人（可能逐项指定过）
    owner = await session.get(User, item.to_owner_id) if item.to_owner_id else takeover
    if owner is None:
        item.wecom_status = "failed"
        item.wecom_error = "接手人已不存在"
        return False
    # 接手人必须**在职**（第六批审查第 3 条）。首次执行时校验过，但重试可能发生在
    # 几天之后 —— 那时接手人可能已经停用。此前重试不查这个，已复现：
    # 接手人已停用，仍照样发出了企微转接调用。
    if owner.status != "active":
        item.wecom_status = "failed"
        item.wecom_error = f"接手人「{owner.name}」已停用，不能接收转接"
        return False

    api = wecom_client.get_client()

    # **先核验外部真实状态再决定要不要重发**（第六批审查第 2/3 条）。
    # 上一次可能是"超时但企微其实已经转成功"——那种情况下本地没来得及落状态，
    # 直接重发会被企微当成重复操作报错，运营看到一堆莫名其妙的失败。
    # 这里先问一次"这个人现在归谁跟"，接手人已在列表里就算已经转好了。
    try:
        follow_users = await api.get_follow_users(contact.external_userid)
    except Exception:
        # 核验本身失败（网络/权限）→ 不硬猜，按未转处理，走下面的正常转接
        follow_users = None
    if follow_users is not None and owner.wecom_userid:
        current_ids = {
            str(row.get("userid")) for row in follow_users if isinstance(row, dict)
        }
        if owner.wecom_userid in current_ids:
            relation.status = "transferred"
            item.wecom_status = "transferred"
            item.wecom_error = None
            # 同上：确认了外部事实就先落库，后面补跟进关系失败也不影响它
            await session.commit()
            await _ensure_takeover_relation(session, contact=contact, owner=owner)
            return True

    if not owner.wecom_userid:
        item.wecom_status = "skipped"
        item.wecom_error = f"接手人「{owner.name}」未绑定企微，本次不发出转接"
        return False
    try:
        await api.transfer_customer(
            external_userid=contact.external_userid,
            handover_userid=handover.wecom_userid or "",
            takeover_userid=owner.wecom_userid,
        )
    except Exception as error:
        item.wecom_status = "failed"
        item.wecom_error = wecom_client.safe_error_text(error)[:500]
        return False
    relation.status = "transferred"
    item.wecom_status = "transferred"
    item.wecom_error = None
    # **外部已发生的事实立刻落库**（R10(c)，2026-10-06 修）：企微那边一旦转过去
    # 就收不回来。此前重试全程只有一个外层 commit，中间任何一步抛异常都会把
    # "已经转过去了"跟着回滚 —— 本地永远记着"没转"，下次重试得靠
    # `get_follow_users` 复核才补得回来（进程中断就彻底对不上）。
    # 首次执行路径早就是这么分段的（先 commit 外部结果，再做 CRM 变更），
    # 这里补齐同样的纪律。
    # ⚠️ 必须放在**补跟进关系之前**：补关系那步自己也可能出错，
    # 而它出错不该把已经发生的外部转接一起带走。
    await session.commit()
    # 接手人名下补一条跟进关系 —— **与首次执行共用同一段逻辑**（第 11 条）：
    # 此前重试只把原关系标成已转接，不补接手人的关系，
    # 于是"重试成功"之后接手人在列表里看不到这个客户。
    await _ensure_takeover_relation(session, contact=contact, owner=owner)
    return True


async def _ensure_takeover_relation(
    session: AsyncSession, *, contact: WeComExternalContact, owner: User
) -> None:
    """接手人名下补一条跟进关系（幂等）。

    已存在就不动 —— 首次执行与重试都调这一段，不能因为重试多插一条重复关系。
    """
    if not owner.wecom_userid:
        return
    duplicate = (
        await session.execute(
            select(WeComFollowRelationship).where(
                WeComFollowRelationship.external_contact_id == contact.id,
                WeComFollowRelationship.wecom_userid == owner.wecom_userid,
            )
        )
    ).scalars().first()
    if duplicate is not None:
        return
    now = datetime.now(UTC)
    session.add(
        WeComFollowRelationship(
            external_contact_id=contact.id,
            wecom_userid=owner.wecom_userid,
            add_time=now,
            add_way="离职继承",
            status="active",
            last_sync_at=now,
        )
    )


def _system_user(actor: User) -> CurrentUser:
    """把发起交接的人包装成 `CurrentUser`，供只记 `operator_id` 的调用使用。

    只用于归属变更的留痕（`transfer_customer` 只读 `user.id`），
    所以权限与数据范围给空集/全量即可 —— 这里不做任何鉴权判断。
    """
    return CurrentUser(actor, set(), [], "all")


# ---- 同步任务查询（API §10 sync-jobs）------------------------------------


def serialize_job(job: WeComSyncJob) -> dict:
    from app.modules.wecom.model import SYNC_JOB_STATUS, SYNC_JOB_TYPES

    return {
        "id": job.id,
        "job_type": job.job_type,
        "job_type_label": SYNC_JOB_TYPES.get(job.job_type, job.job_type),
        "status": job.status,
        "status_label": SYNC_JOB_STATUS.get(job.status, job.status),
        "operator_id": job.operator_id,
        "started_at": job.started_at,
        "finished_at": job.finished_at,
        "success_count": job.success_count,
        "fail_count": job.fail_count,
        "error_message": job.error_message,
        "detail": job.detail,
        # 仅运行中的同步任务有；其他任务/已结束任务为 None。
        "progress": _SYNC_PROGRESS.get(job.id) if job.status == "running" else None,
    }


async def unmatched_user_impacts(session: AsyncSession) -> dict:
    """与自动生成线索一致，只统计确实被账号匹配阻断的好友。"""
    from app.modules.wecom.lead_import import HOLD_UNMAPPED, _plan, _snapshot

    snapshot = await _snapshot(session)
    _, users, followers, _ = snapshot
    _, _, held_map = _plan(snapshot)
    blocked_ids = {cid for cid, reason in held_map.items() if reason == HOLD_UNMAPPED}
    contacts_by_member: dict[str, set[int]] = {}
    for relation in followers:
        if relation.external_contact_id in blocked_ids:
            contacts_by_member.setdefault(relation.wecom_userid, set()).add(
                relation.external_contact_id
            )

    member_ids = list(contacts_by_member)
    member_rows = (await session.execute(
        select(WeComUser).where(WeComUser.wecom_userid.in_(member_ids))
    )).scalars().all() if member_ids else []
    member_map = {member.wecom_userid: member for member in member_rows}
    user_map = {user.id: user for user in users}
    all_members = (await session.execute(select(WeComUser))).scalars().all()
    # 与首页「未匹配账号」指标同口径：只按 WeComUser.user_id 是否为空统计。
    total_unmatched = sum(1 for member in all_members if member.user_id is None)

    items = []
    for wecom_userid, contact_ids in contacts_by_member.items():
        member = member_map.get(wecom_userid)
        crm_user = user_map.get(member.user_id) if member and member.user_id else None
        if crm_user is not None and crm_user.status == 'active':
            crm_status_label = 'CRM 账号未匹配此企微'
        elif member is not None and member.user_id is not None:
            crm_status_label = 'CRM 账号不可用'
        else:
            crm_status_label = '未关联 CRM 账号'
        items.append({
            'wecom_userid': wecom_userid,
            'name': member.name if member else None,
            'pending_contacts': len(contact_ids),
            'crm_status_label': crm_status_label,
        })
    items.sort(
        key=lambda item: (
            -item['pending_contacts'],
            (item['name'] or '').casefold(),
            item['wecom_userid'],
        )
    )
    blocking_users = len(items)
    return {
        'total_unmatched_users': total_unmatched,
        'blocking_users': blocking_users,
        'blocked_contacts': len(blocked_ids),
        'blocked_relations': sum(len(ids) for ids in contacts_by_member.values()),
        'other_unmatched_users': max(total_unmatched - blocking_users, 0),
        'items': items,
    }


async def readiness(session: AsyncSession) -> dict:
    """企微配置与数据就绪度：界面据此显示"还差什么"，不用瞎猜。"""
    counts = {
        "wecom_users": (
            await session.execute(select(func.count()).select_from(WeComUser))
        ).scalar_one(),
        "external_contacts": (
            await session.execute(select(func.count()).select_from(WeComExternalContact))
        ).scalar_one(),
        "follow_relations": (
            await session.execute(select(func.count()).select_from(WeComFollowRelationship))
        ).scalar_one(),
        "unmatched_users": (
            await session.execute(
                select(func.count())
                .select_from(WeComUser)
                .where(WeComUser.user_id.is_(None))
            )
        ).scalar_one(),
    }
    # 「可导入联系人」：2026-12-05 起改成「可生成线索」的人数，
    # 与「预览生成线索」同一套判定；字段名保留是为了不动旧前端与既有调用方。
    from app.modules.wecom.lead_import import preview_lead_import

    preview = await preview_lead_import(session)
    counts["importable_contacts"] = preview["import_leads"]
    counts["unbound_contacts"] = preview["held_contacts"]
    counts["hold_reasons"] = preview["held_reasons"]
    counts["generated_leads"] = await session.scalar(select(func.count()).select_from(
        WeComExternalContact).where(WeComExternalContact.normalize_status == "leaded"))
    from app.core.config import settings

    return {
        "auto_leads": settings.scheduler_enabled,
        "configured": {
            "corp_id": bool(settings.wecom_corp_id),
            "agent_id": bool(settings.wecom_agent_id),
            "contact_secret": bool(settings.wecom_contact_secret),
            "external_contact_secret": bool(settings.wecom_external_contact_secret),
            "callback": wecom_client.get_client().callback_ready(),
        },
        "can_sync_contact": settings.wecom_contact_ready,
        "can_sync_external": settings.wecom_external_ready,
        "transfer_enabled": settings.wecom_transfer_enabled,
        "counts": counts,
    }


__all__ = [
    "WeComUser",
    "Contact",
    "bind_customer",
    "create_customer_from_contact",
    "ignore_contact",
    "readiness",
    "serialize_job",
    "sync_departments",
    "sync_external_contacts",
    "sync_follow_relations",
    "sync_users",
    "transfer_relations",
    "unbound_candidates",
    "unbound_contacts",
    "unmatched_user_impacts",
]


async def cleanup_deleted_friend_lead_followers(
    session: AsyncSession, *, days: int = 7
) -> dict:
    """客户删好友满 N 天：把该员工从对应线索的跟进人里移出。

    只处理仍未结束的线索；还有别的跟进人就继续跟，移空了退回公海。
    员工已停用的账号不在这里处理（停用当天已经统一移出）。
    返回 `{"removed": 移出关系数, "pooled": 退回公海线索数}`。
    """
    from datetime import UTC, datetime, timedelta

    from sqlalchemy import exists, func

    from app.core.audit import write_audit
    from app.modules.lead.followers import (
        has_active_followers,
        remove_lead_follower,
    )
    from app.modules.lead.model import Lead, LeadFollower
    from app.modules.user.model import User
    from app.modules.wecom.model import WeComExternalContact, WeComFollowRelationship

    cutoff = datetime.now(UTC) - timedelta(days=days)
    deleted_link = exists(
        select(WeComFollowRelationship.id)
        .join(
            WeComExternalContact,
            WeComExternalContact.id == WeComFollowRelationship.external_contact_id,
        )
        .where(
            WeComFollowRelationship.wecom_userid == User.wecom_userid,
            WeComExternalContact.external_userid == Lead.external_userid,
            WeComFollowRelationship.status == "deleted",
            func.coalesce(
                WeComFollowRelationship.last_sync_at, WeComFollowRelationship.add_time
            )
            <= cutoff,
        )
    )
    rows = (
        await session.execute(
            select(LeadFollower, Lead)
            .join(Lead, Lead.id == LeadFollower.lead_id)
            .join(User, User.id == LeadFollower.user_id)
            .where(
                LeadFollower.deleted_at.is_(None),
                Lead.deleted_at.is_(None),
                Lead.status.in_(("pending", "assigned", "following")),
                User.status == "active",
                User.wecom_userid.is_not(None),
                deleted_link,
            )
            .with_for_update(of=LeadFollower)
        )
    ).all()

    removed = 0
    pooled = 0
    for follower, lead in rows:
        if not await remove_lead_follower(session, lead.id, follower.user_id):
            continue
        removed += 1
        if not await has_active_followers(session, lead.id):
            lead.status = "pending"
            pooled += 1
        await write_audit(
            session,
            operator_id=None,
            action="remove_follower",
            business_type="lead",
            business_id=lead.id,
            before={"follower_id": follower.user_id, "reason": f"客户删除好友满{days}天"},
            after={"removed": True},
            source="SCHEDULER",
        )
    await session.flush()
    return {"removed": removed, "pooled": pooled}
