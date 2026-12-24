"""Only contacts blocked by a real issue should require intervention."""
from types import SimpleNamespace

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.audit import AuditLog
from app.core.errors import AppError
from app.modules.customer.model import Customer
from app.modules.lead.model import Lead, LeadFollower
from app.modules.user.model import User
from app.modules.wecom import service
from app.modules.wecom.lead_import import auto_generate, HOLD_UNMAPPED, HOLD_NO_FOLLOWER, HOLD_NAME
from app.modules.wecom.model import WeComExternalContact, WeComFollowRelationship, WeComSyncJob, WeComUser
from conftest import make_engine, SyncSessionAsAsync


@pytest.fixture
def contacts():
    engine = make_engine()
    for model in (WeComExternalContact, WeComFollowRelationship, WeComSyncJob, WeComUser, AuditLog):
        model.__table__.create(engine, checkfirst=True)
    with Session(engine) as db:
        for i in (1, 2, 3):
            db.add(User(id=i, username=f"login{i}", name=f"员工{i}", status="active",
                        password_hash="x", wecom_userid=f"W{i}" if i != 3 else None))
            db.add(WeComUser(wecom_userid=f"W{i}", name=f"成员{i}", user_id=i if i != 3 else None))
        for i, name in enumerate(["周", "王", "李", "", "忽略", "周"], 1):
            db.add(WeComExternalContact(id=i, external_userid=f"X{i}", name=name,
                                        normalize_status="ignored" if i == 5 else "pending"))
        for cid, uid in [(1,1),(1,2),(2,3),(4,1),(5,1),(6,1)]:
            db.add(WeComFollowRelationship(external_contact_id=cid, wecom_userid=f"W{uid}", status="active"))
        db.commit()
        yield db, SyncSessionAsAsync(db)
    engine.dispose()


@pytest.mark.anyio
async def test_auto_create_once_and_followers(contacts):
    db, session = contacts
    assert await auto_generate(session) == 2
    db.commit()
    assert await auto_generate(session) == 0
    assert db.query(WeComSyncJob).one().status == "success"
    assert db.query(AuditLog).one().source == "SYSTEM"
    assert db.query(Customer).count() == 0
    assert db.query(Lead).count() == 2
    lead = db.query(Lead).filter_by(external_userid="X1").one()
    assert lead.name == "周" and lead.owner_id is None
    assert set(db.scalars(select(LeadFollower.user_id).where(LeadFollower.lead_id == lead.id))) == {1, 2}
    assert db.get(WeComExternalContact, 5).normalize_status == "ignored"
    with pytest.raises(AppError):
        await service.ignore_contact(session, user=SimpleNamespace(id=1), contact_id=1)
    assert db.get(WeComExternalContact, 1).normalize_status == "leaded"


@pytest.mark.anyio
async def test_exceptions_and_late_binding(contacts):
    db, session = contacts
    counts = (await service.readiness(session))["counts"]
    assert counts["importable_contacts"] == 2 and counts["unbound_contacts"] == 3
    assert counts["hold_reasons"] == {HOLD_UNMAPPED:1, HOLD_NAME:1, HOLD_NO_FOLLOWER:1}
    rows, total = await service.unbound_contacts(session, keyword=None, page=1, page_size=20, exceptions_only=True)
    assert total == 3 and {row["id"] for row in rows} == {2,3,4}
    assert (await service.unmatched_user_impacts(session))["blocked_contacts"] == 1
    assert await auto_generate(session) == 2
    db.commit()
    db.get(User, 3).wecom_userid = "W3"
    db.commit()
    assert await auto_generate(session) == 1
    db.commit()
    counts = (await service.readiness(session))["counts"]
    assert counts["generated_leads"] == 3 and counts["unbound_contacts"] == 2
    assert (await service.unmatched_user_impacts(session))["blocking_users"] == 0
    assert await auto_generate(session) == 0


@pytest.mark.anyio
async def test_company_exception_reasons_match_individual_leads(contacts):
    from app.modules.wecom.grouping import company_groups

    db, session = contacts
    for cid in (1, 2, 3, 4):
        db.get(WeComExternalContact, cid).raw_data = {"corp_full_name": "测试日用品有限公司"}
    db.commit()
    options = dict(exceptions_only=True, keyword="日用品", page=1, page_size=20)
    groups, count = await company_groups(session, hold_reason=None, **options)
    assert count == 1
    rows = groups[0]["contacts"]
    assert {row["id"]: row["import_hold_reason"] for row in rows} == {
        2: HOLD_UNMAPPED, 3: HOLD_NO_FOLLOWER, 4: HOLD_NAME,
    }
    assert all(not row["import_hold_peers"] for row in rows)
    filtered, count = await company_groups(session, hold_reason=HOLD_UNMAPPED, **options)
    assert count == 1 and filtered[0]["contact_count"] == 1
    assert filtered[0]["follower_names"] == ["成员3"]
    assert filtered[0]["hold_reasons"] == [HOLD_UNMAPPED]
