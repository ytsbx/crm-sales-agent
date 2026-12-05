"""企微好友生成线索：添加人归属、幂等、姓名/公司口径。

这批不测 HTTP：计划的判定（谁算添加人、什么情况扣住、什么情况不重复生成）
全在 `_plan` 里，用内存快照就能覆盖，测起来比起服务快得多。
"""
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as Obj

from app.modules.wecom.lead_import import (
    HOLD_NAME,
    HOLD_NO_FOLLOWER,
    HOLD_UNMAPPED,
    _plan,
)


BASE = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)


def contact(i=1, *, name='张三', full='', short='', uid=None):
    return Obj(
        id=i,
        external_userid=uid or f'ext-{i}',
        name=name,
        corp_name=short,
        raw_data={'corp_full_name': full},
        last_sync_at=None,
    )


def user(i=1, uid='staff-1', status='active'):
    return Obj(id=i, wecom_userid=uid, status=status)


def rel(i=1, *, row_id=1, uid='staff-1', add_time=None, remark='', remark_corp='', mobile=''):
    return Obj(
        id=i,
        external_contact_id=row_id,
        wecom_userid=uid,
        status='active',
        add_time=add_time or BASE,
        remark=remark,
        remark_corp_name=remark_corp,
        remark_mobile=mobile,
        add_way='search',
    )


def lead(i=1, uid='ext-1'):
    return Obj(id=i, external_userid=uid)


def snapshot(rows, users=None, followers=None, leads=None):
    # 默认给每条企微行配一个「staff-1 加的他」，否则全都会因为没人跟进而被扣住。
    return (
        rows,
        users if users is not None else [user()],
        followers if followers is not None else [rel(i=r.id, row_id=r.id) for r in rows],
        leads or [],
    )


def test_all_adders_become_followers_without_owner():
    """加过好友的同事全部进跟进人，不再指定负责人。"""
    rows = [contact(1)]
    followers = [
        rel(1, uid='staff-1', add_time=BASE + timedelta(days=3)),
        rel(2, uid='staff-2', add_time=BASE),
    ]
    summary, ready, held = _plan(snapshot(rows, [user(1, 'staff-1'), user(2, 'staff-2')], followers))
    assert summary['import_leads'] == 1 and not held
    assert 'owner_id' not in ready[0]
    assert ready[0]['other_followers'] == 1
    # 两个加过好友的同事都记成共同跟进人：只记添加人，另一个人在线索中心看不到
    assert ready[0]['follower_ids'] == [2, 1]


def test_no_follower_and_unmapped_follower_are_held():
    rows = [contact(1), contact(2)]
    followers = [rel(1, row_id=1, uid='ghost')]
    summary, ready, held = _plan(snapshot(rows, [user(1, 'staff-1')], followers))
    assert summary['import_leads'] == 0
    assert held[1] == HOLD_UNMAPPED
    assert held[2] == HOLD_NO_FOLLOWER


def test_remark_name_wins_over_nickname_and_company_becomes_hint():
    """备注名才是销售认得的称呼；公司名只做建议，不直接当客户。"""
    rows = [contact(1, name='。', full='甲有限公司')]
    followers = [rel(1, remark='张总', mobile='13800000000')]
    _summary, ready, _held = _plan(snapshot(rows, followers=followers))
    assert ready[0]['name'] == '张总'
    assert ready[0]['company'] == '甲有限公司'
    assert ready[0]['mobile'] == '13800000000'


def test_placeholder_company_is_not_a_hint():
    rows = [contact(1, short='未命名企业')]
    _summary, ready, _held = _plan(snapshot(rows))
    assert ready[0]['company'] == ''


def test_empty_name_is_held():
    rows = [contact(1, name='')]
    summary, ready, held = _plan(snapshot(rows))
    assert summary['import_leads'] == 0
    assert held[1] == HOLD_NAME


def test_existing_lead_is_not_created_twice():
    rows = [contact(1), contact(2)]
    summary, ready, _held = _plan(snapshot(rows, leads=[lead(9, 'ext-1')]))
    assert summary['existing_leads'] == 1
    assert summary['import_leads'] == 1
    assert [item['row'].id for item in ready] == [2]


def test_inactive_user_does_not_receive_leads():
    rows = [contact(1)]
    summary, _ready, held = _plan(snapshot(rows, [user(1, 'staff-1', status='disabled')]))
    assert summary['import_leads'] == 0
    assert held[1] == HOLD_UNMAPPED
