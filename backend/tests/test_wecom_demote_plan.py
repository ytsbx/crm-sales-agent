"""存量企微个人客户降级：归属取「最早在职跟进人」，不是 owner_id。

线上 486 条客户是 2026-12-01 导入的，`customers.owner_id` 按新口径一律为空，
真实归属在 `customer_followers` + 企微跟进关系里。脚本若照抄 owner_id，
这批人会变成无主线索掉进公共池。
"""
from datetime import UTC, datetime

import pytest

from app.modules.customer.model import Contact, Customer, CustomerFollower
from app.modules.user.model import User
from app.modules.wecom.model import WeComExternalContact, WeComFollowRelationship
from scripts.demote_wecom_personal_customers import _plan

BASE = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)


def _user(uid: int, wecom_userid: str) -> User:
    return User(
        id=uid,
        name=f"业务员{uid}",
        username=f"u{uid}",
        password_hash="x",
        status="active",
        wecom_userid=wecom_userid,
    )


@pytest.mark.anyio
async def test_plan_uses_earliest_follower_not_empty_owner(db_session):
    bind = db_session.get_bind()
    for table in (WeComExternalContact.__table__, WeComFollowRelationship.__table__):
        table.create(bind, checkfirst=True)

    db_session.add_all([_user(1, "staff-1"), _user(2, "staff-2"), _user(3, "staff-3")])
    db_session.add_all([
        Customer(id=1, name="张三", customer_type="个人", source="企业微信"),
        Customer(id=2, name="李四", customer_type="个人", source="企业微信"),
    ])
    db_session.add_all([
        Contact(id=1, customer_id=1, name="张三", external_userid="ext-1"),
        Contact(id=2, customer_id=2, name="李四", external_userid="ext-2"),
    ])
    db_session.add_all([
        WeComExternalContact(id=1, external_userid="ext-1", normalize_status="created"),
        WeComExternalContact(id=2, external_userid="ext-2", normalize_status="created"),
    ])
    db_session.add_all([
        # 张三被 2 号后加、1 号先加：归属应是 1 号，2 号仍是共同跟进人
        WeComFollowRelationship(
            id=1, external_contact_id=1, wecom_userid="staff-1",
            status="active", add_time=BASE,
        ),
        WeComFollowRelationship(
            id=2, external_contact_id=1, wecom_userid="staff-2",
            status="active", add_time=BASE.replace(hour=10),
        ),
        # 李四没有任何企微跟进关系：退回客户跟进人
        CustomerFollower(customer_id=2, user_id=3, source="wecom_import"),
    ])
    db_session.add_all([
        CustomerFollower(customer_id=1, user_id=1, source="wecom_import"),
        CustomerFollower(customer_id=1, user_id=2, source="wecom_import"),
    ])
    db_session.commit()

    from conftest import SyncSessionAsAsync

    rows = {row["customer_id"]: row for row in await _plan(SyncSessionAsAsync(db_session))}
    assert rows[1]["owner_id"] == 1
    assert rows[1]["follower_ids"] == [1, 2]
    assert rows[2]["owner_id"] == 3
    assert rows[2]["follower_ids"] == [3]
