"""企微镜像 → 客户中心。先预览后确认；来源关联是重试幂等依据。"""
from collections import Counter, defaultdict
from datetime import UTC, datetime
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
# 2026-12-04 主人口径：导入时就提示，不能先建进来再让人到列表里猜。
HOLD_DUP_REMARK = '同一跟进人给多个客户写了相同备注，需先补区分'

def _name(value) -> str:
    return str(value or '').strip()


def _key(value) -> str:
    return _name(value).casefold()


def company_names(contact: WeComExternalContact) -> tuple[str, str]:
    raw = contact.raw_data if isinstance(contact.raw_data, dict) else {}
    return _name(raw.get("corp_full_name")), _name(contact.corp_name)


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
    from app.modules.settings.service import DEFAULT_SETTINGS

    weights = dedup or DEFAULT_SETTINGS['dedup_scoring']
    threshold = int(weights.get('threshold', DEFAULT_SETTINGS['dedup_scoring']['threshold']))

    def _name_score(left_name: str, right_name: str) -> int:
        score, _ = similarity_score(
            left={'name': left_name, 'customer_type': '企业'},
            right={'name': right_name, 'customer_type': '企业'},
            weights=weights,
        )
        return score if score > 0 and score >= threshold else 0

    def name_candidate(left: str, right: str, left_brand: str, right_brand: str) -> bool:
        return (
            name_prefilter_hit(left, right)
            or name_prefilter_hit(right, left)
            or bool(left_brand and left_brand in right)
            or bool(right_brand and right_brand in left)
        )

    names_by_contact = {}
    company_labels: dict[str, tuple[str, str, str, list]] = {}
    for contact in rows:
        full, short = company_names(contact)
        names_by_contact[contact.id] = (full, short)
        label = full or short
        if label:
            key = _key(label)
            if key not in company_labels:
                company_labels[key] = (label, normalize_name_text(label), brand_prefix(label), [])
            company_labels[key][3].append(contact)

    # 本批重名先扣住（2026-12-04）：企微昵称本来就可能是「。」「T」，
    # 同一个人在企微里给几个客户写同一个备注也很常见。直接建档后客户中心
    # 就是几行一模一样的名字，事后只能靠「重名」标签补救；不如导入前就让
    # 加人的业务员把备注补成能区分的（公司/地区/职位），再重新同步导入。
    #
    # 判定按「每个跟进人自己看到的标题」算：他给客户填了备注就用备注，
    # 没填才用昵称。两个不同业务员各自有个「张总」不算重名——他们互相
    # 看不到对方的列表，扣住只会白拦。
    remark_by_row: dict[tuple[int, str], str] = {}
    for f in followers:
        if f.status != 'active':
            continue
        text = _name(getattr(f, 'remark', ''))
        if text:
            remark_by_row[(f.external_contact_id, f.wecom_userid)] = text
    # 只查个人客户，且只在「备注名」上查：
    # - 企业客户的标题是公司名，同名会并进同一个分组，不是「几个客户重名」；
    # - 昵称同名（两个「张三」）不等于同一个人，原规则就是各建各的，
    #   这里不能借机改成扣单，否则常见姓名会把整批导入卡死。
    display_hits: dict[tuple[str, str], list] = defaultdict(list)
    for r in rows:
        full, short = company_names(r)
        if full or short:
            continue
        for uid in follows[r.id]:
            text = remark_by_row.get((r.id, uid))
            if text:
                display_hits[(uid, _key(text))].append(r)

    groups = {}
    held = []
    # 同公司多联系人一起判定归属；名单上要能告诉用户「这条自己是单人跟进，
    # 是同公司的其它联系人由别人跟进」，否则共用一个原因会看起来自相矛盾。
    peer_map: dict[int, list[str]] = {}
    for r in rows:
        full, short = names_by_contact[r.id]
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
        if not reason and kind == '个人':
            for uid in follows[r.id]:
                text = remark_by_row.get((r.id, uid))
                if not text:
                    continue
                peers = display_hits[(uid, _key(text))]
                if len(peers) <= 1:
                    continue
                reason = HOLD_DUP_REMARK
                peer_map[r.id] = [
                    f'同名备注（{text}）：{_name(peer.name) or "未命名"}'
                    for peer in peers
                    if peer.id != r.id
                ][:5]
                break
        if not reason and not full and short:
            # 不只提示“同简称”的人：像“臣烨泰”和“臣烨泰科技”这种相似写法，
            # 也要出现在相关项里，否则人工处理时看不出可能是同一家。
            related: dict[int, str] = {}
            short_key = _key(short)
            normalized_short = normalize_name_text(short)
            short_brand = brand_prefix(short)
            for other_key, (other_label, other_normalized, other_brand, others) in company_labels.items():
                same = other_key == short_key
                if not same and (
                    not name_candidate(normalized_short, other_normalized, short_brand, other_brand)
                    or not _name_score(short, other_label)
                ):
                    continue
                for peer in others:
                    if peer.id == r.id:
                        continue
                    peer_name = _name(peer.name) or '未命名'
                    related[peer.id] = (
                        f'同简称联系人：{peer_name}' if same
                        else f'相似简称联系人：{peer_name}（{other_label}）'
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

    # 公司名称疑似重复时，保留人工确认。
    similar: dict[int, set[str]] = {}
    new_company_groups = [
        g for g in groups.values() if g['kind'] == '企业' and g['target'] is None
    ]
    existing_companies = [
        (normalize_name_text(c.name), c.name)
        for c in customers
        if c.deleted_at is None and c.status == 'active' and c.customer_type == '企业'
    ]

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
            if score:
                scored.append((score, candidate_name))
        scored.sort(reverse=True)
        similar[id(group)] = {f'已有客户：{name}' for _score, name in scored[:5]}
    pending_names = [
        (group, normalize_name_text(group['name']), brand_prefix(group['name']))
        for group in new_company_groups
    ]
    for index, (first, first_key, first_brand) in enumerate(pending_names):
        for second, second_key, second_brand in pending_names[index + 1:]:
            if not name_candidate(first_key, second_key, first_brand, second_brand):
                continue
            if _name_score(first['name'], second['name']):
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
