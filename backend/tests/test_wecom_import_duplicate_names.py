"""企微导入前就拦重名（2026-12-04 主人口径）。

口径：不能先建进来再让人到客户中心猜谁是谁——导入预览阶段就扣住，
让加人的业务员回企微把备注补成能区分的，再重新同步导入。

只拦「同一个跟进人给多个个人客户写了同一个备注」；昵称同名（两个「张三」）
不等于同一个人，仍按原规则各建各的。不同业务员的「张总」互不可见，不拦。
"""

from types import SimpleNamespace

import pytest

from app.modules.wecom.customer_import import HOLD_DUP_REMARK, _plan


def _row(row_id, name, userid):
    return SimpleNamespace(
        id=row_id, name=name, external_userid=userid, corp_name="",
        raw_data={}, last_sync_at=None, normalize_status="pending",
        crm_contact_id=None, crm_customer_id=None,
    )


def _user(uid, wecom_userid):
    return SimpleNamespace(id=uid, status="active", wecom_userid=wecom_userid)


_follow_seq = {"id": 0}


def _follow(ext_id, wecom_userid, remark=None):
    _follow_seq["id"] += 1
    return SimpleNamespace(
        id=_follow_seq["id"], external_contact_id=ext_id, wecom_userid=wecom_userid,
        status="active", remark=remark, add_time=None,
    )


def _snapshot(rows, users, follows):
    return (rows, users, [], [], follows, [])


def _reasons(result):
    summary, ready, held_map, _ = result
    return summary, ready, held_map


@pytest.mark.anyio
async def test_same_follower_same_remark_is_held_before_import():
    rows = [_row(1, "久而久之", "E1"), _row(2, "圆啊圆", "E2")]
    users = [_user(7, "ME")]
    follows = [
        _follow(1, "ME", "张总"),
        _follow(2, "ME", "张总"),
    ]
    summary, ready, held = _reasons(_plan(_snapshot(rows, users, follows), "hold"))
    assert ready == []
    assert held == {1: HOLD_DUP_REMARK, 2: HOLD_DUP_REMARK}
    assert summary["import_contacts"] == 0
    assert summary["held_reasons"][HOLD_DUP_REMARK] == 2


@pytest.mark.anyio
async def test_distinct_remarks_import_normally():
    rows = [_row(1, "久而久之", "E1"), _row(2, "圆啊圆", "E2")]
    users = [_user(7, "ME")]
    follows = [
        _follow(1, "ME", "张总-义乌"),
        _follow(2, "ME", "张总-宁波"),
    ]
    summary, ready, held = _reasons(_plan(_snapshot(rows, users, follows), "hold"))
    assert held == {}
    assert summary["import_contacts"] == 2


@pytest.mark.anyio
async def test_same_nickname_without_remark_is_not_blocked():
    """昵称同名不是同一个人，原来就各建各的，不能借重名把常见姓名全卡住。"""
    rows = [_row(1, "。", "E1"), _row(2, "。", "E2")]
    users = [_user(7, "ME")]
    follows = [_follow(1, "ME"), _follow(2, "ME")]
    summary, ready, held = _reasons(_plan(_snapshot(rows, users, follows), "hold"))
    assert held == {}
    assert summary["new_personal_customers"] == 2


@pytest.mark.anyio
async def test_same_nickname_for_different_followers_is_not_blocked():
    """两个业务员各自加了「张总」，彼此看不到对方的列表，不该扣住。"""
    rows = [_row(1, "张总", "E1"), _row(2, "张总", "E2")]
    users = [_user(7, "ME"), _user(8, "OTHER")]
    follows = [_follow(1, "ME"), _follow(2, "OTHER")]
    summary, ready, held = _reasons(_plan(_snapshot(rows, users, follows), "hold"))
    assert held == {}
    assert summary["new_personal_customers"] == 2
