import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace as Obj
from unittest.mock import AsyncMock
import pytest
from sqlalchemy.orm import Session
from app.core.errors import AppError
from app.modules.oa import business_gates as gates, client
from app.modules.dingtalk.model import OaInstance
from app.modules.inquiry import service
from tests.test_oa_sample_inquiry_flow import _engine
from tests.conftest import SyncSessionAsAsync
from test_batch7_cost_lifecycle import case  # noqa: F401


@pytest.mark.parametrize('overall,milestone,allowed',[
    ('pending','approved',True),('approved','approved',True),('pending','pending',False),
    ('approved','rejected',False),('withdrawn','approved',False),('rejected','approved',False),
    ('submitting','approved',False),('needs_review','approved',False),
    ('approved',None,True),('pending',None,False),
    ('approved','missing_section',False)])
def test_formal_quote_uses_pricing_phase_not_whole_request(monkeypatch,overall,milestone,allowed):
    monkeypatch.setattr(client,'configured',lambda:False)
    with Session(_engine()) as raw:
        if milestone is None:
            result={}  # 现行模板不产出阶段摘要 → 整单判断
        elif milestone=='missing_section':
            result={'business_stages':{'sample':{'status':'approved'}}}  # 有摘要却缺报价段 → 防呆拒收
        else:
            result={'business_stages':{'quotation':{'status':milestone}}}
        raw.add(OaInstance(oa_type='inquiry',inquiry_id=1,inquiry_version=1,idempotency_key='stage',submit_round=1,
            status=overall,result=result,created_at=datetime.now(UTC)))
        raw.commit()
        action=gates.require_inquiry_items_approved(SyncSessionAsAsync(raw),[Obj(inquiry_id=1)])
        if allowed:asyncio.run(action)
        else:
            with pytest.raises(AppError,match='核价/报价复核'):asyncio.run(action)


def test_existing_quote_blocks_second_creation_before_business_writes(monkeypatch):
    inquiry=Obj(id=1,root_id=None,opportunity_id=None,deleted_at=None,status="open",superseded_at=None)
    session=Obj(execute=AsyncMock(return_value=Obj(scalar_one=lambda:inquiry)), refresh=AsyncMock())
    monkeypatch.setattr(service,'linked_quotes_for',AsyncMock(return_value={1:[{'id':8,'quote_no':'Q-8'}]}))
    validate=AsyncMock()
    monkeypatch.setattr(service,'validate_links',validate)
    with pytest.raises(AppError,match='Q-8'):
        asyncio.run(service.create_quote_from_inquiry(session,inquiry=inquiry,user=None,unit_cost=1,quoted_price=2))
    validate.assert_not_awaited()


def test_draft_blocked_before_writes_without_oa(monkeypatch):
    inquiry=Obj(id=1,root_id=None,opportunity_id=None,customer_id=1,contact_id=None,
                deleted_at=None,status="open",superseded_at=None,version=1)
    session=Obj(execute=AsyncMock(side_effect=[Obj(scalar_one=lambda:inquiry),Obj(first=lambda:None,all=lambda:[]),
                Obj(all=lambda:[])]),refresh=AsyncMock())
    monkeypatch.setattr(service,'linked_quotes_for',AsyncMock(return_value={}))
    validate=AsyncMock(side_effect=RuntimeError('reached existing draft validation'))
    monkeypatch.setattr(service,'validate_links',validate)
    with pytest.raises(AppError,match='审批通过'):
        asyncio.run(service.create_quote_from_inquiry(session,inquiry=inquiry,user=None,unit_cost=1,quoted_price=2))
    validate.assert_not_awaited()

@pytest.mark.anyio
async def test_quote_links_include_history_once_and_ignore_deleted_quotes(case):
    from test_batch7_cost_lifecycle import build
    from app.modules.quote import service as quotes
    raw, session, quote, version = case
    await build(raw, session, version, cost='complete')
    item = (await quotes.version_items(session, version.id))[0]
    item.inquiry_id = 42
    await session.flush()
    links = await service.linked_quotes_for(session, [42])
    assert links[42] == [{'id':quote.id, 'quote_no':quote.quote_no}]
    quote.deleted_at = datetime.now(UTC)
    await session.flush()
    assert await service.linked_quotes_for(session, [42]) == {}


@pytest.mark.anyio
async def test_unreviewed_quote_document_is_watermarked_draft(monkeypatch):
    from app.modules.bizdoc import service as docs
    from app.modules.quote import service as quotes
    from app.core.errors import ErrorCode
    version=Obj(approval_status='approved', sent_at=None)
    session=Obj(get=AsyncMock(return_value=version))
    monkeypatch.setattr(docs,'build_quote_doc',AsyncMock(return_value={'owner_id':1,'source':{}}))
    monkeypatch.setattr(docs,'ensure_in_scope',AsyncMock())
    monkeypatch.setattr(docs,'current_template',AsyncMock(return_value=Obj(id=1)))
    monkeypatch.setattr(quotes,'ensure_items_cost_complete',AsyncMock())
    monkeypatch.setattr(quotes,'version_items',AsyncMock(return_value=[Obj(inquiry_id=1)]))
    monkeypatch.setattr(quotes,'master_confirmation_problems',AsyncMock(return_value=[]))
    monkeypatch.setattr(quotes,'version_charges',AsyncMock(return_value=[]))
    monkeypatch.setattr(quotes,'quote_freight_unconfirmed_reason',lambda charges, version:None)
    monkeypatch.setattr(gates,'require_inquiry_items_approved',AsyncMock(side_effect=AppError(ErrorCode.STATUS_NOT_ALLOWED,'报价阶段未通过',422)))
    persist=AsyncMock(return_value=Obj(status='draft'))
    monkeypatch.setattr(docs,'_persist',persist)
    result=await docs.generate_quote_doc(session,quote_version_id=1,user=Obj(id=1))
    assert result.status=='draft'
    assert '报价阶段未通过' in persist.call_args.kwargs['draft_reason']
    quotes.ensure_items_cost_complete.assert_awaited_once_with(session,version_id=1,check_inquiry_approval=False)

@pytest.mark.anyio
@pytest.mark.parametrize("opportunity_id", [None, 1])
async def test_actual_quote_draft_requires_approved_oa_and_not_duplicated(case, opportunity_id):
    from decimal import Decimal
    from app.modules.inquiry.model import CustomInquiry
    from app.modules.oa.inquiry import require_submittable
    from test_batch7_cost_lifecycle import USER
    raw, session, old_quote, old_version = case
    from app.modules.opportunity.model import OpportunityItem
    from app.modules.shipment.model import JstBuyerLink, JstDrpLink, JstShipment
    for model in (JstBuyerLink,JstDrpLink,JstShipment):
        model.__table__.create(raw.get_bind(),checkfirst=True)
    OpportunityItem.__table__.create(raw.get_bind(), checkfirst=True)
    CustomInquiry.__table__.create(raw.get_bind(), checkfirst=True)
    inquiry=CustomInquiry(id=42,title='定制询价',inquiry_no='TEST-XQ',
        description='内部准备',quantity=10,customer_id=1,opportunity_id=opportunity_id,created_by=1)
    raw.add(inquiry)
    await session.flush()
    OaInstance.__table__.create(raw.get_bind(), checkfirst=True)
    with pytest.raises(AppError, match='审批通过'):
        await service.create_quote_from_inquiry(session,inquiry=inquiry,user=USER,
            unit_cost=Decimal('5'),quoted_price=Decimal('10'))
    raw.add(OaInstance(id=1,provider='self_oa',inquiry_id=42,inquiry_version=1,
        idempotency_key='test',instance_id='test',status='approved',created_at=datetime.now(UTC)))
    raw.flush()
    with pytest.raises(AppError, match='登记出厂价'):
        await service.create_quote_from_inquiry(session,inquiry=inquiry,user=USER,
            unit_cost=Decimal('5'),quoted_price=Decimal('10'))
    inquiry.extra = {"factory_price": "5"}
    raw.flush()
    result=await service.create_quote_from_inquiry(session,inquiry=inquiry,user=USER,
        unit_cost=Decimal('5'),quoted_price=Decimal('10'))
    assert result['quote'].status=='draft'
    assert result['quote'].opportunity_id is None
    assert inquiry.opportunity_id == opportunity_id
    assert result['version'].approval_status=='not_submitted'
    assert result['item'].inquiry_id==42
    assert inquiry.status == "converted"
    await require_submittable(session, inquiry)
    result["version"].sent_at = datetime.now(UTC)
    await session.flush()
    with pytest.raises(AppError, match="内部报价草稿"):
        await require_submittable(session, inquiry)
    result["version"].sent_at = None
    await session.flush()
    with pytest.raises(AppError,match='已关联报价'):
        await service.create_quote_from_inquiry(session,inquiry=inquiry,user=USER,
            unit_cost=Decimal('6'),quoted_price=Decimal('12'))
    inquiry.superseded_at = datetime.now(UTC)
    await session.flush()
    with pytest.raises(AppError, match="当前需求版本"):
        await require_submittable(session, inquiry)
    with pytest.raises(AppError, match="最新询价"):
        await service.lock_quote_source(session, inquiry, quote_id=old_quote.id)
    assert (await service.lock_quote_source(session, inquiry, quote_id=result["quote"].id)).id == inquiry.id
    inquiry.status = "archived"
    await session.flush()
    with pytest.raises(AppError, match="已归档"):
        await service.lock_quote_source(session, inquiry)


@pytest.mark.anyio
@pytest.mark.parametrize('status', ['pending','rejected','withdrawn','needs_review','approved'])
async def test_price_requires_latest_round_of_current_revision(case, status):
    raw, session, _, _ = case
    OaInstance.__table__.create(raw.get_bind(), checkfirst=True)
    inquiry = Obj(id=7, version=2, deleted_at=None, superseded_at=None)
    for i, (version, state) in enumerate([(1,'approved'),(2,'approved'),(2,status)],1):
        raw.add(OaInstance(id=i, provider='self_oa', inquiry_id=7, inquiry_version=version,
            idempotency_key=str(i), instance_id=str(i), submit_round=i, status=state,
            created_at=datetime.now(UTC), result={'business_stages':{'quotation':{'status':'approved'}}}))
    raw.flush()
    assert await service.approved_prices(session, [inquiry]) == ({7} if status == 'approved' else set())
    inquiry.version = 3
    with pytest.raises(AppError, match='审批通过'):
        await service.require_price_approval(session, inquiry)


@pytest.mark.anyio
async def test_inquiry_approval_ids_ignore_other_businesses(case):
    raw, session, _, _ = case
    OaInstance.__table__.create(raw.get_bind(), checkfirst=True)
    for i, kind in enumerate(['sample', 'contract', 'inquiry', 'inquiry'], 1):
        raw.add(OaInstance(id=i, oa_type=kind, provider='self_oa', inquiry_id=14 if i < 3 else 15,
            inquiry_version=1, idempotency_key=str(i), instance_id=str(i), submit_round=i,
            status='rejected', created_at=datetime.now(UTC)))
    raw.flush()
    assert await service.inquiry_approval_ids(session, [14, 15, 16]) == {15}
    assert await service.inquiry_approval_ids(session, []) == set()
