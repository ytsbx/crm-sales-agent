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

from sqlalchemy import select, text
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


def _text(value) -> str:
    return str(value or '').strip()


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


async def _snapshot(session: AsyncSession, *, lock: bool = False):
    query = select(WeComExternalContact).where(
        WeComExternalContact.normalize_status == 'pending',
        WeComExternalContact.crm_contact_id.is_(None),
        WeComExternalContact.crm_customer_id.is_(None),
    ).order_by(WeComExternalContact.id)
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
            add_time = rel.add_time or datetime.max.replace(tzinfo=UTC)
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
        name = _text(getattr(owner_rel, 'remark', '')) or _text(row.name)
        if not name or len(name) > 64:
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


async def lead_hold_details(session: AsyncSession) -> dict[int, str]:
    """待处理列表用：只返回会卡住「生成线索」的联系人及原因。

    与 ``preview_lead_import`` 共用 ``_snapshot`` / ``_plan``，避免列表按旧
    「企微建客户」规则提示、预览却按新「人先进线索」规则放行。
    """
    _, _, held = _plan(await _snapshot(session))
    return held


async def preview_lead_import(session: AsyncSession) -> dict:
    summary, _, _ = _plan(await _snapshot(session))
    return summary


async def auto_generate(session):
    """Only import synced, eligible contacts. No external calls or empty job records."""
    from app.modules.wecom.service import _lock_contact_sync
    if not await _lock_contact_sync(session, wait=False):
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
