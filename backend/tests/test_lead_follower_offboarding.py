"""员工离职 / 客户删好友后，线索跟进人的自动清理（2026-12-05 主人口径）。"""

from datetime import UTC, datetime, timedelta

import pytest

from app.core.audit import AuditLog
from app.modules.lead.followers import (
    add_lead_followers,
    offboard_user_from_leads,
)
from app.modules.lead.model import Lead, LeadFollower
from app.modules.user.model import User
from app.modules.wecom.model import WeComExternalContact, WeComFollowRelationship
from app.modules.wecom.service import cleanup_deleted_friend_lead_followers
from conftest import SyncSessionAsAsync


@pytest.mark.anyio
async def test_offboard_user_leaves_other_followers_and_returns_empty_lead_to_pool(db_session):
    AuditLog.__table__.create(db_session.get_bind(), checkfirst=True)
    shared = Lead(name="两人跟", status="following")
    solo = Lead(name="只有他", status="following")
    converted = Lead(name="已转化", status="converted")
    db_session.add_all([shared, solo, converted])
    db_session.flush()
    session = SyncSessionAsAsync(db_session)
    await add_lead_followers(session, shared.id, [101, 102], source="wecom")
    await add_lead_followers(session, solo.id, [101], source="wecom")
    await add_lead_followers(session, converted.id, [101], source="wecom")
    db_session.commit()

    removed, pooled = await offboard_user_from_leads(
        session, 101, operator_id=1, reason="员工账号停用"
    )
    db_session.commit()

    assert (removed, pooled) == (2, 1)
    assert shared.status == "following"
    assert solo.status == "pending"
    assert converted.status == "converted"
    active = {
        (row.lead_id, row.user_id)
        for row in db_session.query(LeadFollower).filter(LeadFollower.deleted_at.is_(None))
    }
    assert active == {(shared.id, 102), (converted.id, 101)}
    audits = db_session.query(AuditLog).filter_by(action="remove_follower").all()
    assert len(audits) == 2


@pytest.mark.anyio
async def test_deleted_friend_removes_follower_only_after_grace_period(db_session):
    for model in (WeComExternalContact, WeComFollowRelationship):
        model.__table__.create(db_session.get_bind(), checkfirst=True)
    AuditLog.__table__.create(db_session.get_bind(), checkfirst=True)
    db_session.add(User(id=101, name="张三", username="zhangsan", password_hash="x",
                        status="active", wecom_userid="u101"))
    contact = WeComExternalContact(external_userid="ext-1", name="客户甲")
    db_session.add(contact)
    db_session.flush()
    fresh = WeComFollowRelationship(
        external_contact_id=contact.id, wecom_userid="u101", status="deleted",
        last_sync_at=datetime.now(UTC) - timedelta(days=3),
    )
    lead = Lead(name="客户甲", external_userid="ext-1", status="following")
    db_session.add_all([fresh, lead])
    db_session.flush()
    session = SyncSessionAsAsync(db_session)
    await add_lead_followers(session, lead.id, [101], source="wecom")
    db_session.commit()

    result = await cleanup_deleted_friend_lead_followers(session, days=7)
    db_session.commit()
    assert result == {"removed": 0, "pooled": 0}
    assert lead.status == "following"

    # 把“刚删 3 天”的那条改成 8 天前，模拟时间过去
    fresh.last_sync_at = datetime.now(UTC) - timedelta(days=8)
    db_session.commit()
    result = await cleanup_deleted_friend_lead_followers(session, days=7)
    db_session.commit()
    assert result == {"removed": 1, "pooled": 1}
    assert lead.status == "pending"
    assert db_session.query(LeadFollower).filter_by(
        lead_id=lead.id, user_id=101, deleted_at=None
    ).count() == 0


@pytest.mark.anyio
async def test_offboard_user_removes_customer_followers_without_touching_customer(db_session):
    from app.modules.customer.followers import offboard_user_from_customers
    from app.modules.customer.model import Customer, CustomerFollower

    AuditLog.__table__.create(db_session.get_bind(), checkfirst=True)
    CustomerFollower.__table__.create(db_session.get_bind(), checkfirst=True)
    solo = Customer(name="只有他", pool_status="private", status="active")
    shared = Customer(name="两人跟", pool_status="private", status="active")
    db_session.add_all([solo, shared])
    db_session.flush()
    db_session.add_all([
        CustomerFollower(customer_id=solo.id, user_id=901, source="manual"),
        CustomerFollower(customer_id=shared.id, user_id=901, source="manual"),
        CustomerFollower(customer_id=shared.id, user_id=902, source="manual"),
    ])
    db_session.commit()

    removed = await offboard_user_from_customers(
        SyncSessionAsAsync(db_session), 901, operator_id=1, reason="员工账号停用"
    )
    db_session.commit()

    assert removed == 2
    assert solo.pool_status == "private"  # 不放入公海
    assert solo.status == "active"        # 客户档案不动
    active = {
        (row.customer_id, row.user_id)
        for row in db_session.query(CustomerFollower).filter(CustomerFollower.deleted_at.is_(None))
    }
    assert active == {(shared.id, 902)}
    audits = db_session.query(AuditLog).filter_by(
        action="remove_follower", business_type="customer"
    ).all()
    assert len(audits) == 2
