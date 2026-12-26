"""企微好友 → 线索（2026-12-05 主人口径）。

原口径是「企微镜像 → 客户中心」：一个外部联系人建一个客户，线上 3,135 家客户里
2,936 家因此是「企业微信 / 个人」，客户中心实际装的是微信通讯录。

新口径：
1. 企微进来的好友先落**线索**（一条外部联系人 = 一条线索），归属取企微里的
   **添加人**（跟进关系里 add_time 最早、且能映射到唯一在职 CRM 账号的那位）；
   所有加过这个好友的同事都记成**共同跟进人**（`lead_followers`），
   谁都不要因为「不是添加人」而在线索中心看不到；
2. 线索由添加人补公司信息，再走既有的「线索转客户」，人在那一步挂成公司下的联系人；
3. 客户中心只按公司看，人挂在公司下面。

这里刻意**不**做公司分组：分组会把「同公司的三个人」合成一条记录，而线索是
按人跟进的（谁加的好友谁维护）。同公司多人的合并发生在转客户那一步 ——
由人工确认并入已有公司，见 lead/router.convert_lead 的查重闸门。
"""
from collections import Counter, defaultdict
from datetime import UTC, datetime
import hashlib
import json

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit import write_audit
from app.core.errors import AppError, ErrorCode
from app.modules.lead.model import Lead
from app.modules.user.model import User
from app.modules.wecom.model import WeComExternalContact, WeComFollowRelationship
from app.modules.wecom.service import finish_job, start_job

HOLD_NO_FOLLOWER = '没有跟进员工，无法确定添加人'
HOLD_UNMAPPED = '添加人没有对应的 CRM 账号'
HOLD_NAME = '联系人姓名为空或超长'

#: 归一状态机新增一档：已生成线索（原先是 created 已建客户 / bound 已关联）。
NORMALIZE_LEADED = 'leaded'
_MISSING_ADD_TIME = datetime.max.replace(tzinfo=UTC)


def _text(value) -> str:
    return str(value or '').strip()


def _lead_name(remark, nickname) -> str:
    name = _text(remark) or _text(nickname)
    return name if len(name) <= 64 else ''


def _company_fields(contact: WeComExternalContact, relations: list[WeComFollowRelationship]) -> list[str]:
    """Company hints use only the dedicated enterprise fields from WeCom."""
    raw = contact.raw_data if isinstance(contact.raw_data, dict) else {}
    values = (
        raw.get('corp_full_name'),
        contact.corp_name,
        *(rel.remark_corp_name for rel in relations),
    )
    return [name[:200] for value in values
            if (name := _text(value)) != '未命名企业' and any(ch.isalnum() for ch in name)]


def _company_of(contact: WeComExternalContact, relations: list[WeComFollowRelationship]) -> str:
    return next(iter(_company_fields(contact, relations)), '')


def repair_company_hint(suggestion: str, contact: WeComExternalContact,
                        relations: list[WeComFollowRelationship]) -> str | None:
    """Repair only a demonstrably invalid or ordinary-contact-remark hint."""
    companies = _company_fields(contact, relations)
    if suggestion in companies:
        return suggestion
    invalid = not any(ch.isalnum() for ch in suggestion) or suggestion == '未命名企业'
    from_contact_remark = any(_text(rel.remark)[:200] == suggestion for rel in relations)
    if invalid or from_contact_remark:
        return companies[0] if companies else None
    return suggestion


def _pending_contacts():
    return select(WeComExternalContact).where(
        WeComExternalContact.normalize_status == 'pending',
        WeComExternalContact.crm_contact_id.is_(None),
        WeComExternalContact.crm_customer_id.is_(None),
    )


async def _snapshot(session: AsyncSession, *, lock: bool = False):
    query = _pending_contacts().order_by(WeComExternalContact.id)
    if lock:
        query = query.with_for_update().execution_options(populate_existing=True)
    rows = (await session.execute(query)).scalars().all()
    users_query = select(User).order_by(User.id)
    if lock:
        users_query = users_query.with_for_update().execution_options(populate_existing=True).execution_options(populate_existing=True)
    users = (await session.execute(users_query)).scalars().all()
    followers = (await session.execute(
        select(WeComFollowRelationship).where(
            WeComFollowRelationship.external_contact_id.in_([r.id for r in rows]),
            WeComFollowRelationship.status == 'active',
        ).order_by(WeComFollowRelationship.id)
    )).scalars().all() if rows else []
    leads = (await session.execute(
        select(Lead).where(Lead.external_userid.is_not(None))
    )).scalars().all()
    return rows, users, followers, leads


def _plan(snapshot):
    rows, users, followers, leads = snapshot
    mapped: dict[str, set[int]] = defaultdict(set)
    for u in users:
        if u.status == 'active' and u.wecom_userid:
            mapped[u.wecom_userid].add(u.id)
    by_row: dict[int, list] = defaultdict(list)
    for rel in followers:
        by_row[rel.external_contact_id].append(rel)

    already = {lead.external_userid: lead for lead in leads if lead.external_userid}

    ready: list[dict] = []
    existing: list[str] = []
    held: list[tuple[int, str]] = []

    for row in rows:
        if row.external_userid in already:
            # 幂等：同一个人再同步一次，不生成第二条线索。
            existing.append(row.external_userid)
            continue
        relations = by_row.get(row.id, [])
        if not relations:
            held.append((row.id, HOLD_NO_FOLLOWER))
            continue
        # 添加人 = add_time 最早、且能映射到唯一在职账号的那位。
        # 同一个人被三个同事加过时，「谁先加的」才是要维护资料的人；
        # 其余人留在企微跟进关系里，不抢线索归属。
        candidates: list[tuple[datetime, int, int]] = []
        has_unmapped = False
        for rel in relations:
            crm_ids = mapped.get(rel.wecom_userid, set())
            if len(crm_ids) != 1:
                has_unmapped = True
                continue
            add_time = rel.add_time or _MISSING_ADD_TIME
            candidates.append((add_time, rel.id, next(iter(crm_ids))))
        if not candidates:
            held.append((row.id, HOLD_UNMAPPED if has_unmapped else HOLD_NO_FOLLOWER))
            continue
        candidates.sort(key=lambda item: (item[0], item[1]))
        owner_rel = next(rel for rel in relations if rel.id == candidates[0][1])
        # 加过这个好友的同事全部记成共同跟进人（不再指定负责人）。
        # 一个好友被三个人加很常见：只记添加人，另外两人在线索中心就看不到，
        # 与「企业微信加了的都要能看见」的口径不符。
        follower_ids: list[int] = []
        for _add_time, _rel_id, crm_id in candidates:
            if crm_id not in follower_ids:
                follower_ids.append(crm_id)

        # 名字取添加人在企微里给别人写的备注，其次昵称 —— 备注是销售自己认得的称呼。
        name = _lead_name(getattr(owner_rel, 'remark', ''), row.name)
        if not name:
            held.append((row.id, HOLD_NAME))
            continue
        company = _company_of(row, relations)
        mobile = _text(getattr(owner_rel, 'remark_mobile', ''))
        add_way = _text(getattr(owner_rel, 'add_way', ''))
        ready.append({
            'row': row,
            'name': name,
            'company': company,
            'mobile': mobile,
            'follower_ids': follower_ids,
            'source_detail': f'企微添加 · {add_way}' if add_way else '企微添加',
            'other_followers': len(candidates) - 1,
        })

    signature = {
        'rows': [[r.id, r.external_userid, r.name, r.corp_name, r.raw_data,
                  r.last_sync_at.isoformat() if r.last_sync_at else None] for r in rows],
        'users': [[u.id, u.wecom_userid, u.status] for u in users],
        'followers': [[f.id, f.external_contact_id, f.wecom_userid, f.status, f.remark,
                       f.remark_corp_name, f.remark_mobile, f.add_way,
                       f.add_time.isoformat() if f.add_time else None] for f in followers],
        'leads': sorted(already),
    }
    digest = hashlib.sha256(json.dumps(signature, ensure_ascii=False, sort_keys=True, default=str).encode()).hexdigest()

    summary = {
        'digest': digest,
        'pending_contacts': len(rows),
        'import_leads': len(ready),
        'existing_leads': len(existing),
        'with_company_hint': sum(1 for item in ready if item['company']),
        'held_contacts': len(held),
        'held_reasons': dict(Counter(reason for _, reason in held)),
    }
    return summary, ready, dict(held)


async def lead_review(session: AsyncSession) -> tuple[int, dict[int, str], dict[str, set[int]]]:
    """列表只读判定字段。导入预览和执行仍使用完整快照校验变更。"""
    contact, follow = WeComExternalContact, WeComFollowRelationship
    mapped = (select(User.wecom_userid)
              .where(User.status == 'active', User.wecom_userid != '')
              .group_by(User.wecom_userid).having(func.count() == 1).subquery())
    existing = select(Lead.id).where(
        Lead.external_userid == contact.external_userid, Lead.external_userid != ''
    ).exists()
    # 与 _plan 一致，已生成线索（包括已删除）的好友不参与判定。
    # 每人可匹配的跟进关系排在前面，再按添加时间和关系编号选第一位。
    query = (_pending_contacts().with_only_columns(
        contact.id, contact.name, follow.id, follow.wecom_userid, follow.remark,
        mapped.c.wecom_userid,
    ).outerjoin_from(contact, follow, (follow.external_contact_id == contact.id) & (follow.status == 'active'))
       .outerjoin(mapped, mapped.c.wecom_userid == follow.wecom_userid)
       .where(~existing)
       .order_by(contact.id, mapped.c.wecom_userid.is_(None),
                 func.coalesce(follow.add_time, _MISSING_ADD_TIME), follow.id))

    ready = 0
    held: dict[int, str] = {}
    blocked: dict[str, set[int]] = {}
    previous = None
    for cid, name, rel_id, member, remark, account in await session.execute(query):
        if cid != previous:
            previous = cid
            if rel_id is None:
                held[cid] = HOLD_NO_FOLLOWER
            elif account is None:
                held[cid] = HOLD_UNMAPPED
            elif not _lead_name(remark, name):
                held[cid] = HOLD_NAME
            else:
                ready += 1
        # 仅当该好友的所有跟进员工均无法匹配时，每位员工才计入影响人数。
        if held.get(cid) == HOLD_UNMAPPED:
            blocked.setdefault(member, set()).add(cid)
    return ready, held, blocked


async def lead_hold_details(session: AsyncSession) -> dict[int, str]:
    _, held, _ = await lead_review(session)
    return held


async def preview_lead_import(session: AsyncSession) -> dict:
    summary, _, _ = _plan(await _snapshot(session))
    return summary


async def _has_auto_candidate(session: AsyncSession) -> bool:
    """每轮只查当前可匹配的添加人，账号恢复、老好友改备注等不依赖同步时间。"""
    contact, follow = WeComExternalContact, WeComFollowRelationship
    mapped = (select(User.wecom_userid)
              .where(User.status == 'active', User.wecom_userid != '')
              .group_by(User.wecom_userid).having(func.count() == 1))
    existing = select(Lead.id).where(Lead.external_userid == contact.external_userid).exists()
    # 先按与 _plan 相同的顺序找到添加人，再检查姓名。不能用后加员工的备注替代。
    ranked = (_pending_contacts().with_only_columns(
        contact.name, follow.remark,
        func.row_number().over(partition_by=contact.id, order_by=(
            func.coalesce(follow.add_time, _MISSING_ADD_TIME), follow.id,
        )).label('position'),
    ).join_from(contact, follow, follow.external_contact_id == contact.id)
       .where(follow.status == 'active', follow.wecom_userid.in_(mapped), ~existing)
       .subquery())
    names = select(ranked.c.name, ranked.c.remark).where(ranked.c.position == 1)
    return any(_lead_name(remark, nickname) for nickname, remark in await session.execute(names))


async def auto_generate(session):
    """Only import synced, eligible contacts. No external calls or empty job records."""
    from app.modules.wecom.service import _lock_contact_sync
    if not await _lock_contact_sync(session, wait=False):
        return 0
    if not await _has_auto_candidate(session):
        return 0
    summary = await preview_lead_import(session)
    if not summary["import_leads"]:
        return 0
    result = await execute_lead_import(session, digest=summary["digest"], source="SYSTEM")
    return result["import_leads"]


async def execute_lead_import(session: AsyncSession, *, digest: str, operator_id=None, source='WEB'):
    try:
        dialect = session.get_bind().dialect.name
    except AttributeError:
        dialect = 'sqlite'
    if dialect == 'postgresql':
        await session.execute(text("SELECT pg_advisory_xact_lock(hashtext('crm:wecom-lead-import'))"))
    summary, ready, _ = _plan(await _snapshot(session, lock=True))
    if summary['digest'] != digest:
        raise AppError(ErrorCode.VERSION_CONFLICT, '企微联系人或跟进人已变化，请重新预览后确认', 409)
    if source == "SYSTEM" and not ready:
        return summary
    job = await start_job(session, job_type='wecom_lead_import', operator_id=operator_id)
    now = datetime.now(UTC)
    for item in ready:
        row = item['row']
        lead = await session.execute(
            select(Lead).where(Lead.external_userid == row.external_userid)
        )
        if lead.scalars().first() is not None:
            # 锁内复查：预览到提交之间别处已经生成过，直接跳过而不是报错。
            continue
        record = Lead(
            name=item['name'][:200],
            company_name=None,
            contact_name=item['name'][:64],
            mobile=item['mobile'] or None,
            source='企业微信',
            source_detail=item['source_detail'][:255],
            status='following',
            owner_id=None,
            created_by=operator_id,
            external_userid=row.external_userid,
            wecom_contact_id=row.id,
            suggested_company=item['company'] or None,
            remark='企业微信添加；补全公司信息后转客户，人员挂在公司下面。',
            last_followup_at=None,
        )
        session.add(record)
        await session.flush()
        from app.modules.lead.followers import add_lead_followers

        await add_lead_followers(
            session,
            record.id,
            item['follower_ids'],
            source='wecom',
            created_by=operator_id,
        )
        row.normalize_status = NORMALIZE_LEADED
        row.normalized_by = operator_id
        row.normalized_at = now
    finish_job(job, success=summary['import_leads'], fail=0 if source == 'SYSTEM' else summary['held_contacts'], detail=summary)
    result = {**summary, 'job_id': job.id}
    await write_audit(session, operator_id=operator_id, source=source,
                      action='wecom_import_leads', business_type='integration',
                      business_id=job.id, after=result)
    await session.flush()
    return result
