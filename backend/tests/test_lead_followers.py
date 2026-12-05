"""线索共同跟进人：可见性与转化同步（2026-12-05 主人口径）。

- 企微加过的同事都能在线索中心看到同一条线索；
- 其中任何一人转化后，其余跟进人同步成为客户跟进人。
"""
import pytest
from starlette.requests import Request

from app.core.audit import AuditLog
from app.modules.customer.model import Customer, CustomerFollower
from app.modules.lead.followers import add_lead_followers
from app.modules.lead.model import Lead, LeadFollower
from app.modules.lead.router import convert_lead
from app.modules.lead.schema import LeadConvert
from app.modules.lead.service import apply_data_scope, build_lead_stmt
from conftest import SyncSessionAsAsync, follow_customer, make_user


def _lead_ids(raw, stmt) -> list[int]:
    return [row.id for row in raw.execute(stmt).scalars().all()]


@pytest.mark.anyio
async def test_lead_visible_to_all_followers_not_only_owner(db_session):
    owner_lead = Lead(name="张三", owner_id=101, status="assigned")
    other_lead = Lead(name="李四", owner_id=103, status="assigned")
    pool_lead = Lead(name="王五", owner_id=None, status="pending")
    db_session.add_all([owner_lead, other_lead, pool_lead])
    db_session.commit()
    session = SyncSessionAsAsync(db_session)
    await add_lead_followers(session, owner_lead.id, [101, 102], source="wecom")
    await add_lead_followers(session, other_lead.id, [103], source="wecom")
    db_session.commit()

    # 102 不是负责人，但企微里加过这个好友：列表里要能看到
    follower = make_user(102, permissions={"lead:view"}, data_scope="self")
    stmt = await apply_data_scope(build_lead_stmt(), follower, session)
    assert _lead_ids(db_session, stmt) == [owner_lead.id]

    # 没加过的人看不到别人名下的，也看不到没人跟进的（后者只给主管）
    stranger = make_user(104, permissions={"lead:view"}, data_scope="self")
    stmt = await apply_data_scope(build_lead_stmt(), stranger, session)
    assert _lead_ids(db_session, stmt) == []

    # 管理员 all：全部可见
    admin = make_user(1, permissions={"lead:view"}, data_scope="all")
    stmt = await apply_data_scope(build_lead_stmt(), admin, session)
    assert set(_lead_ids(db_session, stmt)) == {owner_lead.id, other_lead.id, pool_lead.id}


@pytest.mark.anyio
async def test_lead_conversion_syncs_all_followers_to_customer(db_session):
    """102 转化线索后，负责人 101 和 102 都成为客户跟进人。"""
    AuditLog.__table__.create(db_session.get_bind(), checkfirst=True)
    from app.modules.settings.model import SystemSetting

    SystemSetting.__table__.create(db_session.get_bind(), checkfirst=True)
    lead = Lead(name="周转箱采购", owner_id=101, status="assigned", mobile="13800000000")
    db_session.add(lead)
    db_session.commit()
    session = SyncSessionAsAsync(db_session)
    await add_lead_followers(session, lead.id, [101, 102], source="wecom")
    db_session.commit()

    request = Request({"type": "http", "headers": []})
    user = make_user(102, permissions={"lead:convert", "lead:view"})
    result = await convert_lead(
        lead.id,
        LeadConvert(customer_type="个人", customer_name="张女士"),
        request,
        user,
        session,
    )
    customer_id = result["data"]["customer_id"]
    followers = {
        row.user_id
        for row in db_session.query(CustomerFollower).filter_by(customer_id=customer_id)
    }
    assert followers == {101, 102}


@pytest.mark.anyio
async def test_lead_conversion_existing_customer_keeps_old_and_new_followers(db_session):
    """关联已有客户时：原跟进人保留，线索上的同事也并进来。"""
    AuditLog.__table__.create(db_session.get_bind(), checkfirst=True)
    from app.modules.settings.model import SystemSetting

    SystemSetting.__table__.create(db_session.get_bind(), checkfirst=True)
    customer = Customer(id=9001, name="晨光包装", customer_type="企业", pool_status="private")
    db_session.add(customer)
    db_session.commit()
    follow_customer(db_session, customer.id, 201)
    # 关联已有客户要求转化人本来就能看到这个客户：私有客户按跟进人可见，
    # 所以把 102 也加进去，再验证线索上的 101 会被同步进来。
    follow_customer(db_session, customer.id, 102)
    lead = Lead(name="晨光包装-李经理", owner_id=101, status="assigned")
    db_session.add(lead)
    db_session.commit()
    session = SyncSessionAsAsync(db_session)
    await add_lead_followers(session, lead.id, [101, 102], source="wecom")
    db_session.commit()

    request = Request({"type": "http", "headers": []})
    user = make_user(102, permissions={"lead:convert", "lead:view"})
    result = await convert_lead(
        lead.id,
        LeadConvert(customer_mode="existing", customer_id=customer.id, create_contact=False),
        request,
        user,
        session,
    )
    followers = {
        row.user_id
        for row in db_session.query(CustomerFollower).filter_by(
            customer_id=result["data"]["customer_id"]
        )
    }
    assert followers == {101, 102, 201}


@pytest.mark.anyio
async def test_new_wecom_follower_joins_existing_lead(db_session):
    """后来才加这个好友的同事，同步跟进关系时要补进已有线索。"""
    from app.modules.user.model import User
    from app.modules.wecom.service import _auto_follow_leads

    db_session.add_all([
        User(id=101, name="老王", username="w101", password_hash="x",
             status="active", wecom_userid="staff-1"),
        User(id=102, name="小李", username="w102", password_hash="x",
             status="active", wecom_userid="staff-2"),
    ])
    lead = Lead(id=1, name="张三", owner_id=101, status="assigned")
    converted = Lead(id=2, name="李四", owner_id=101, status="converted",
                     converted_customer_id=9001)
    db_session.add_all([lead, converted])
    db_session.commit()

    from conftest import SyncSessionAsAsync

    added = await _auto_follow_leads(
        SyncSessionAsAsync(db_session),
        {(lead.id, "staff-2"), (converted.id, "staff-2"), (lead.id, "ghost")},
    )
    db_session.commit()
    assert added == 1
    rows = db_session.query(LeadFollower).all()
    assert [(row.lead_id, row.user_id) for row in rows] == [(lead.id, 102)]
