"""企微镜像 → 客户中心。先预览后确认；来源关联是重试幂等依据。"""
from collections import Counter, defaultdict
from datetime import UTC, datetime
import difflib
import hashlib
import json

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit import write_audit
from app.core.similarity import (
    brand_prefix,
    name_prefilter_hit,
    normalize_name_text,
    similarity_score,
)
from app.core.errors import AppError, ErrorCode
from app.modules.contact_util import create_contact_for_customer
from app.modules.customer.model import Contact, Customer, CustomerFollower
from app.modules.user.model import User
from app.modules.wecom.model import WeComExternalContact, WeComFollowRelationship
from app.modules.wecom.service import finish_job, start_job

HOLD_UNMAPPED_FOLLOWER = '有跟进员工没有对应的 CRM 账号'
HOLD_NO_FOLLOWER = '没有跟进员工，无法确定归属'
HOLD_CUSTOMER_IN_POOL = '客户在公海，请先领取后再导入'
HOLD_SIMILAR_COMPANY = '公司名称疑似重复，需人工确认'
HOLD_SHORT_COMPANY_MATCH = '只有公司简称且存在同名记录，需人工确认'
# 同名不等于重复：这里拆开说清楚，避免“明明只有一个客户却提示重名”。
HOLD_SAME_NAME_PERSONAL = '已有同名个人客户，需确认是否同一人'
HOLD_SAME_NAME_MULTIPLE = '存在多条同名客户，需人工确认'
HOLD_SAME_NAME_UNAVAILABLE = '存在同名但不可用的客户，需人工确认'

_COMPANY_SUFFIXES = (
    '股份有限公司', '有限责任公司', '有限公司', '集团', '工厂', '工作室', '商行', '经营部',
)


def _company_norm(name: str) -> str:
    """公司名归一：去空白和常见企业后缀，用于判断“疑似同一家”。"""
    text = (name or '').replace(' ', '').replace('　', '')
    for suffix in _COMPANY_SUFFIXES:
        if text.endswith(suffix) and len(text) > len(suffix):
            text = text[: -len(suffix)]
            break
    return text.casefold()


def _similar_company(a: str, b: str) -> bool:
    """模糊判断两个公司名是否可能是同一家；只用于提示，不自动合并。"""
    na, nb = _company_norm(a), _company_norm(b)
    if not na or not nb or (na == nb and a.strip() == b.strip()):
        return False
    if na == nb:
        return True
    if len(na) >= 3 and na in nb:
        return True
    if len(nb) >= 3 and nb in na:
        return True
    return difflib.SequenceMatcher(None, na, nb).ratio() >= 0.8


def _name(value) -> str:
    return str(value or '').strip()


def _key(value) -> str:
    return _name(value).casefold()


async def _snapshot(session: AsyncSession, *, lock=False):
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
        users_query = users_query.with_for_update().execution_options(populate_existing=True)
    users = (await session.execute(users_query)).scalars().all()
    customers = (await session.execute(select(Customer).order_by(Customer.id))).scalars().all()
    contacts = (await session.execute(select(Contact).where(Contact.external_userid.is_not(None)).order_by(Contact.id))).scalars().all()
    followers = (await session.execute(select(WeComFollowRelationship).where(
        WeComFollowRelationship.external_contact_id.in_([r.id for r in rows]),
        WeComFollowRelationship.status == 'active',
    ).order_by(WeComFollowRelationship.id))).scalars().all() if rows else []
    customer_followers = (
        await session.execute(
            select(CustomerFollower).order_by(CustomerFollower.id)
        )
    ).scalars().all()
    return rows, users, customers, contacts, followers, customer_followers


def _plan(snapshot, policy, dedup: dict | None = None):
    if policy != 'hold':
        raise AppError(ErrorCode.PARAM_ERROR, '未匹配负责人策略无效', 422)
    rows, users, customers, contacts, followers, customer_followers = snapshot
    mapped = defaultdict(set)
    for u in users:
        if u.status == 'active' and u.wecom_userid:
            mapped[u.wecom_userid].add(u.id)
    follows = defaultdict(set)
    follow_add_time = {}
    for r in followers:
        follows[r.external_contact_id].add(r.wecom_userid)
        follow_add_time[(r.external_contact_id, r.wecom_userid)] = getattr(r, 'add_time', None)
    existing = defaultdict(list)
    for c in customers:
        existing[_key(c.name)].append(c)
    linked = {c.external_userid for c in contacts}  # 包括已删除联系人，不能悄悄重建关联。
    company_names = {}
    company_labels: dict[str, tuple[str, list]] = {}
    for contact in rows:
        raw = contact.raw_data if isinstance(contact.raw_data, dict) else {}
        full = _name(raw.get('corp_full_name'))
        short = _name(contact.corp_name)
        company_names[contact.id] = (full, short)
        label = full or short
        if label:
            company_labels.setdefault(_key(label), (label, []))[1].append(contact)

    groups = {}
    held = []
    # 同公司多联系人一起判定归属；名单上要能告诉用户「这条自己是单人跟进，
    # 是同公司的其它联系人由别人跟进」，否则共用一个原因会看起来自相矛盾。
    peer_map: dict[int, list[str]] = {}
    for r in rows:
        full, short = company_names[r.id]
        personal = _name(r.name)
        reason = None
        if not personal or len(personal) > 64:
            reason = '联系人姓名为空或超长'
        elif r.external_userid in linked:
            reason = '已有同来源联系人，请核对关联'
        elif not full and short == '未命名企业':
            # 企微资料里的占位公司名，不能拿来建企业客户。
            reason = '只有公司简称，需确认公司全称'
        # 全称优先；只有简称时，同名联系人或已有客户需要确认。
        kind = '企业' if (full or short) else '个人'
        name = full or short or personal
        if len(name) > 200:
            reason = '客户名称超长'
        matches = existing.get(_key(name), [])
        target = None
        if not reason and matches:
            if kind == '企业' and len(matches) == 1 and matches[0].deleted_at is None and matches[0].status == 'active' and matches[0].customer_type == '企业':
                target = matches[0]
            elif kind == '个人':
                reason = HOLD_SAME_NAME_PERSONAL if len(matches) == 1 else HOLD_SAME_NAME_MULTIPLE
            elif len(matches) > 1:
                reason = HOLD_SAME_NAME_MULTIPLE
            else:
                reason = HOLD_SAME_NAME_UNAVAILABLE
        if not reason and not full and short:
            # 不只提示“同简称”的人：像“臣烨泰”和“臣烨泰科技”这种相似写法，
            # 也要出现在相关项里，否则人工处理时看不出可能是同一家。
            related: dict[int, str] = {}
            for other_key, (other_label, others) in company_labels.items():
                for peer in others:
                    if peer.id == r.id:
                        continue
                    if other_key == _key(short):
                        related[peer.id] = f'同简称联系人：{_name(peer.name) or "未命名"}'
                    elif _similar_company(short, other_label):
                        related[peer.id] = (
                            f'相似简称联系人：{_name(peer.name) or "未命名"}（{other_label}）'
                        )
            if target is not None or related:
                reason = HOLD_SHORT_COMPANY_MATCH
                peers = [f'已有客户：{target.name}'] if target is not None else []
                peers.extend(related[peer_id] for peer_id in sorted(related))
                peer_map[r.id] = peers
        if reason:
            held.append((r.id, reason))
            continue
        group_key = ('企业', _key(full or short)) if (full or short) else ('个人', r.external_userid)
        group = groups.setdefault(group_key, {
            'name': name, 'kind': kind, 'target': target, 'rows': [],
            'follower_ids': set(), 'follower_times': {},
            'has_followers': False, 'has_unmapped': False,
        })
        row_followers: set[int] = set()
        row_times: dict[int, datetime | None] = {}
        if follows[r.id]:
            group['has_followers'] = True
        for uid in follows[r.id]:
            if len(mapped[uid]) != 1:
                group['has_unmapped'] = True
            else:
                crm_user_id = next(iter(mapped[uid]))
                row_followers.add(crm_user_id)
                row_times[crm_user_id] = follow_add_time.get((r.id, uid))
        group['follower_ids'].update(row_followers)
        for crm_user_id, add_time in row_times.items():
            old = group['follower_times'].get(crm_user_id)
            if crm_user_id not in group['follower_times'] or (
                add_time is not None and (old is None or add_time < old)
            ):
                group['follower_times'][crm_user_id] = add_time
        group['rows'].append((r, row_followers, row_times))

    # 公司名模糊查重（2026-11-30 主人确认）：只把疑似同公司的组合标出来让人确认，
    # 不自动合并。比对两类：已有企业客户、本批待建的其它公司组。
    # 「疑似同公司」的口径（2026-12-03 主人确认）：**与右侧候选完全同一套**——
    # 先按名字粗筛（全名子串 / 前 4 字），再用 similarity_score 打分，够阈值才算。
    # 原来这里单独用 difflib 0.8 相似度扫全库，于是出现过同一屏自相矛盾：
    # 「深圳市佰森乐网络科技」和「深圳市易佰网络科技」整串像 84%（判疑似），
    # 但粗筛里谁也不包含谁（右侧候选为空）。同一个概念必须只有一个判定。
    from app.modules.settings.service import DEFAULT_SETTINGS

    weights = dedup or DEFAULT_SETTINGS['dedup_scoring']
    threshold = int(weights.get('threshold', DEFAULT_SETTINGS['dedup_scoring']['threshold']))
    similar: dict[int, set[str]] = {}
    new_company_groups = [
        g for g in groups.values() if g['kind'] == '企业' and g['target'] is None
    ]
    existing_companies = [
        (normalize_name_text(c.name), c.name)
        for c in customers
        if c.deleted_at is None and c.status == 'active' and c.customer_type == '企业'
    ]

    def _name_score(left_name: str, right_name: str) -> int:
        score, _reasons = similarity_score(
            left={'name': left_name, 'customer_type': '企业'},
            right={'name': right_name, 'customer_type': '企业'},
            weights=weights,
        )
        return score

    for group in new_company_groups:
        key = normalize_name_text(group['name'])
        brand = brand_prefix(group['name'])
        scored: list[tuple[int, str]] = []
        for candidate_key, candidate_name in existing_companies:
            if not (
                name_prefilter_hit(key, candidate_key)
                or (brand and brand in candidate_key)
            ):
                continue
            score = _name_score(group['name'], candidate_name)
            if score >= threshold:
                scored.append((score, candidate_name))
        scored.sort(reverse=True)
        similar[id(group)] = {f'已有客户：{name}' for _score, name in scored[:5]}
    for index, first in enumerate(new_company_groups):
        for second in new_company_groups[index + 1:]:
            first_key = normalize_name_text(first['name'])
            second_key = normalize_name_text(second['name'])
            if not (name_prefilter_hit(first_key, second_key) or name_prefilter_hit(second_key, first_key)):
                continue
            if _name_score(first['name'], second['name']) >= threshold:
                similar[id(first)].add(f'待确认：{second["name"]}')
                similar[id(second)].add(f'待确认：{first["name"]}')

    ready = []
    for group in groups.values():
        related = similar.get(id(group))
        if related:
            related_names = sorted(related)
            for rr, _, _ in group['rows']:
                peer_map[rr.id] = related_names
            held.extend((r.id, HOLD_SIMILAR_COMPANY) for r, _, _ in group['rows'])
            continue
        follower_ids = group['follower_ids']
        if not follower_ids:
            reason = HOLD_UNMAPPED_FOLLOWER if group['has_followers'] else HOLD_NO_FOLLOWER
            peers = [(_name(rr.name) or '未命名') for rr, _, _ in group['rows']]
            if len(group['rows']) > 1:
                for row_index, (rr, _, _) in enumerate(group['rows']):
                    peer_map[rr.id] = [name for index, name in enumerate(peers) if index != row_index]
            held.extend((r.id, reason) for r, _, _ in group['rows'])
            continue
        target = group['target']
        if target is not None and target.pool_status == 'public':
            # 公海客户 = 没有跟进人；直接补跟进人等于悄悄替别人认领，扣住走人工领取。
            held.extend((r.id, HOLD_CUSTOMER_IN_POOL) for r, _, _ in group['rows'])
            continue
        # 客户没有默认负责人：所有绑定员工都成为跟进人；联系人不再单独挂 owner。
        group['owner_id'] = None
        group['rows'] = [(r, None) for r, _, _ in group['rows']]
        ready.append(group)
    # 绑定、公司名、负责人、关联及跟进关系变化都会让旧预览失效。
    signature = {
        'policy': policy,
        'review_short_company_matches': True,
        'rows': [[r.id, r.external_userid, r.name, r.corp_name, r.raw_data, r.last_sync_at.isoformat() if r.last_sync_at else None] for r in rows],
        'users': [[u.id, u.wecom_userid, u.status] for u in users],
        'customers': [[c.id, c.name, c.customer_type, c.status, c.pool_status, bool(c.deleted_at)] for c in customers],
        'contacts': [[c.id, c.external_userid, c.customer_id, bool(c.deleted_at)] for c in contacts],
        'followers': [[f.id, f.external_contact_id, f.wecom_userid, f.status] for f in followers],
        'customer_followers': [[f.customer_id, f.user_id, bool(f.deleted_at)] for f in customer_followers],
    }
    digest = hashlib.sha256(json.dumps(signature, ensure_ascii=False, sort_keys=True, default=str).encode()).hexdigest()
    reasons = Counter(reason for _, reason in held)
    held_map = dict(held)
    summary = {
        'digest': digest, 'pending_contacts': len(rows),
        'import_contacts': sum(len(g['rows']) for g in ready),
        'new_company_customers': sum(g['target'] is None and g['kind'] == '企业' for g in ready),
        'new_personal_customers': sum(g['target'] is None and g['kind'] == '个人' for g in ready),
        'existing_customer_contacts': sum(len(g['rows']) for g in ready if g['target'] is not None),
        'import_followers': sum(len(g['follower_ids']) for g in ready),
        'new_unassigned_customers': 0,
        'held_contacts': len(held), 'held_reasons': dict(reasons),
    }
    return summary, ready, held_map, peer_map


async def _dedup_weights(session: AsyncSession) -> dict:
    """查重打分权重/阈值（与客户查重共用一套配置，别在导入里另写一份）。

    读不到配置就退回默认值：这是"锦上添花"的参数，不该让整个待确认列表 500。
    """
    from app.modules.settings import service as settings_service

    try:
        return await settings_service.get_setting(session, 'dedup_scoring') or {}
    except Exception:  # noqa: BLE001 - 配置表缺失/未初始化时按默认口径跑
        return dict(settings_service.DEFAULT_SETTINGS['dedup_scoring'])


async def _plan_from_db(session: AsyncSession, policy='hold', *, lock=False):
    """从库里取快照 + 查重配置，再算计划；预览、待确认列表、执行导入都走这里。"""
    return _plan(
        await _snapshot(session, lock=lock),
        policy,
        dedup=await _dedup_weights(session),
    )


async def preview_import(session: AsyncSession, *, policy='hold'):
    summary, _, _, _ = await _plan_from_db(session, policy)
    return summary


async def import_hold_details(session: AsyncSession) -> tuple[dict[int, str], dict[int, list[str]]]:
    """待确认列表用：与「预览导入」同一套判定，给出每条不能自动导入的原因，
    以及同公司其它联系人的名字（个人客户没有同组）。"""
    summary = await _plan_from_db(session, 'hold')
    return summary[2], summary[3]


async def import_hold_reasons(session: AsyncSession) -> dict[int, str]:
    """只取扣住原因（预览/测试用）。"""
    return (await _plan_from_db(session, 'hold'))[2]


async def execute_import(session: AsyncSession, *, digest: str, policy='hold', operator_id=None, source='WEB'):
    # 同批导入串行；单条归一与本入口同样先锁企微行，再锁客户行。
    try:
        dialect = session.get_bind().dialect.name
    except AttributeError:
        dialect = 'sqlite'
    if dialect == 'postgresql':
        await session.execute(text("SELECT pg_advisory_xact_lock(hashtext('crm:wecom-customer-import'))"))
    summary, groups, _, _ = await _plan_from_db(session, policy, lock=True)
    if summary['digest'] != digest:
        raise AppError(ErrorCode.VERSION_CONFLICT, '客户或跟进人数据已变化，请重新预览后导入', 409)
    job = await start_job(session, job_type='customer_import', operator_id=operator_id)
    now = datetime.now(UTC)
    for group in groups:
        customer = group['target']
        created = customer is None
        if created:
            customer = Customer(name=group['name'], customer_type=group['kind'], country='中国',
                source='企业微信', level=None,
                pool_status='private',
                created_by=operator_id, last_contact_unknown=True,
                remark='企业微信客户导入；原始跟进关系保留在企业微信模块。')
            session.add(customer)
            await session.flush()
        else:
            # 既有客户：只补跟进人，不改负责人、等级、状态或已有联系人。
            customer = (await session.execute(select(Customer).where(Customer.id == customer.id)
                .with_for_update().execution_options(populate_existing=True))).scalars().one()
            if customer.deleted_at is not None or customer.status != 'active':
                raise AppError(ErrorCode.VERSION_CONFLICT, '客户状态已变化，请重新预览', 409)
        from app.modules.customer.followers import add_followers

        follower_ids = set(group['follower_ids'])
        await add_followers(
            session,
            customer.id,
            follower_ids,
            source='wecom_import',
            created_by=operator_id,
        )
        for row, owner in group['rows']:
            contact = await create_contact_for_customer(session, customer_id=customer.id,
                name=_name(row.name), owner_id=owner, source='企业微信')
            contact.external_userid = row.external_userid
            row.crm_customer_id = customer.id
            row.crm_contact_id = contact.id
            row.normalize_status = 'created' if created else 'bound'
            row.normalized_by = operator_id
            row.normalized_at = now
    finish_job(job, success=summary['import_contacts'], fail=summary['held_contacts'], detail=summary)
    result = {**summary, 'job_id': job.id}
    await write_audit(session, operator_id=operator_id, source=source,
        action='wecom_import_customers', business_type='integration', business_id=job.id, after=result)
    await session.flush()
    return result
