"""企微好友生成线索、再转客户的隔离端到端回归。

只覆盖两段最容易断的写库链路：
1. 预览确认后真正生成线索，并把加过好友的同事写成共同跟进人；
2. 线索转客户后，企微镜像回写 ``bound``，下次预览不会再冒回待处理。
"""
from datetime import UTC, datetime

import pytest
from sqlalchemy.orm import Session
from starlette.requests import Request

from app.core.audit import AuditLog
from app.modules.lead.model import Lead, LeadFollower
from app.modules.lead.router import convert_lead
from app.modules.lead.schema import LeadConvert
from app.modules.shipment.model import JstDrpLink
from app.modules.settings.model import SystemSetting
from app.modules.user.model import User
from app.modules.wecom.lead_import import execute_lead_import, preview_lead_import
from app.modules.wecom.model import (
    WeComExternalContact,
    WeComFollowRelationship,
    WeComSyncJob,
    WeComUser,
)
from conftest import SyncSessionAsAsync, make_engine, make_user


@pytest.mark.anyio
async def test_wecom_preview_then_execute_creates_lead_and_follower():
    engine = make_engine()
    for model in (WeComExternalContact, WeComFollowRelationship, WeComUser, WeComSyncJob):
        model.__table__.create(engine)
    AuditLog.__table__.create(engine, checkfirst=True)
    with Session(engine) as raw:
        raw.add_all([
            User(
                id=101, name='张晟源', username='zhangsy', password_hash='!',
                status='active', wecom_userid='ZhangShengYuan',
            ),
            WeComExternalContact(
                id=1, external_userid='ext-generate', name='王总',
                corp_name='隔离测试公司', normalize_status='pending',
            ),
            WeComFollowRelationship(
                external_contact_id=1, wecom_userid='ZhangShengYuan',
                status='active', add_time=datetime(2026, 12, 1, tzinfo=UTC),
                add_way='search',
            ),
        ])
        raw.commit()
        session = SyncSessionAsAsync(raw)
        preview = await preview_lead_import(session)
        assert preview['import_leads'] == 1
        result = await execute_lead_import(
            session, digest=preview['digest'], operator_id=101,
        )
        raw.expire_all()
        assert result['import_leads'] == 1
        lead = raw.query(Lead).filter_by(external_userid='ext-generate').one()
        assert lead.status == 'following'
        assert lead.owner_id is None
        assert lead.suggested_company == '隔离测试公司'
        follower_ids = {
            row.user_id for row in raw.query(LeadFollower).filter_by(lead_id=lead.id)
        }
        assert follower_ids == {101}
        mirror = raw.get(WeComExternalContact, 1)
        assert mirror.normalize_status == 'leaded'
        after = await preview_lead_import(session)
        assert after['pending_contacts'] == 0
        assert after['import_leads'] == 0
    engine.dispose()


@pytest.mark.anyio
async def test_wecom_lead_convert_to_customer_writes_mirror_back():
    engine = make_engine()
    for model in (WeComExternalContact, WeComFollowRelationship, WeComUser, JstDrpLink, SystemSetting):
        model.__table__.create(engine)
    AuditLog.__table__.create(engine, checkfirst=True)
    with Session(engine) as raw:
        raw.add_all([
            User(
                id=101, name='张晟源', username='zhangsy', password_hash='!',
                status='active', wecom_userid='ZhangShengYuan',
            ),
            Lead(
                id=1, name='张总', contact_name='张总', status='following',
                source='企业微信', external_userid='ext-e2e', wecom_contact_id=1,
            ),
            WeComExternalContact(
                id=1, external_userid='ext-e2e', name='张总',
                normalize_status='leaded',
            ),
        ])
        raw.commit()
        session = SyncSessionAsAsync(raw)
        from app.modules.lead.followers import add_lead_followers

        await add_lead_followers(session, 1, [101], source='wecom')
        raw.commit()
        user = make_user(101, permissions={'lead:convert', 'lead:view', 'customer:create'})
        request = Request({'type': 'http', 'headers': []})
        result = await convert_lead(
            1,
            LeadConvert(
                customer_type='企业', customer_name='隔离测试客户',
                create_contact=False,
            ),
            request,
            user,
            session,
        )
        raw.expire_all()
        mirror = raw.get(WeComExternalContact, 1)
        lead = raw.get(Lead, 1)
        assert mirror.normalize_status == 'bound'
        assert mirror.crm_customer_id == result['data']['customer_id']
        assert mirror.crm_contact_id is None
        assert lead.status == 'converted'
        assert lead.wecom_contact_id == 1
        preview = await preview_lead_import(session)
        assert preview['pending_contacts'] == 0
        assert preview['import_leads'] == 0
    engine.dispose()


@pytest.mark.anyio
async def test_wecom_convert_cannot_create_another_exact_distributor_company():
    from app.core.errors import AppError
    from app.modules.customer.model import Customer
    from app.modules.lead.router import deduplicate_lead

    engine = make_engine()
    for model in (WeComExternalContact, WeComFollowRelationship, WeComUser, JstDrpLink, SystemSetting):
        model.__table__.create(engine, checkfirst=True)
    with Session(engine) as raw:
        raw.add_all([
            User(id=101, name="测试销售", username="lead-fixture", password_hash="!", status="active"),
            Customer(id=7, name="星航商贸有限公司", customer_type="企业", pool_status="public"),
            JstDrpLink(drp_co_id="500", customer_id=7),
            Lead(id=1, name="张总", contact_name="张总", status="following",
                 source="企业微信", suggested_company="星航商贸有限公司"),
        ])
        raw.commit()
        session = SyncSessionAsAsync(raw)
        from app.modules.lead.followers import add_lead_followers

        await add_lead_followers(session, 1, [101], source="wecom")
        raw.commit()
        user = make_user(101, permissions={"lead:convert", "lead:view", "customer:create", "customer:view"})
        candidates = (await deduplicate_lead(1, user, session))["data"]["candidates"]
        assert [(c["id"], c["distribution"]) for c in candidates] == [(7, True)]
        with pytest.raises(AppError, match="已有同名分销客户"):
            await convert_lead(
                1, LeadConvert(customer_type="企业", customer_name="星航商贸 有限公司",
                               create_contact=False, duplicate_confirmed=True),
                Request({"type": "http", "headers": []}), user, session,
            )
        assert raw.query(Customer).count() == 1
        assert raw.get(Lead, 1).status == "following"
    engine.dispose()
