"""去商机主线：使用全新内存 SQLite 验证真实写入、旧来源和权限边界。"""
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError
from sqlalchemy import func, select
from starlette.requests import Request

from app.core.errors import AppError
from app.core.idempotency import RequestKey
from app.core.retired_opportunity import readonly_legacy_opportunity
from app.modules.agent import tools
from app.modules.customer.model import Customer
from app.modules.inquiry import service as inquiries
from app.modules.inquiry.model import CustomInquiry
from app.modules.lead.schema import LeadConvert
from app.modules.opportunity.model import Opportunity
from app.modules.order import router as orders
from app.modules.order.model import SalesOrder, SalesOrderItem
from app.modules.order.schema import RepurchaseQuoteRequest
from app.modules.quote import service as quotes
from app.modules.quote.model import Quote, QuoteItem
from app.modules.quote.schema import QuoteCreate, QuoteClone
from app.modules.sample import sources
from app.modules.sample.model import SampleItem
from app.modules.sample.schema import SampleCreate
from app.modules.task.refs import normalize_task_refs
from test_batch7_cost_lifecycle import case, USER, build, NOW  # noqa: F401

def approve_inquiry(raw, inquiry):
    from app.modules.dingtalk.model import OaInstance
    OaInstance.__table__.create(raw.get_bind(), checkfirst=True)
    raw.add(OaInstance(id=inquiry.id, inquiry_id=inquiry.id, inquiry_version=1, provider="self_oa",
        instance_id=str(inquiry.id), idempotency_key=str(inquiry.id), status="approved", created_at=NOW))
    raw.flush()


REQUEST = Request({'type': 'http', 'method': 'POST', 'headers': [], 'client': ('127.0.0.1', 1)})

@pytest.mark.parametrize('schema,payload', [
    (QuoteCreate, {'customer_id': 1}), (QuoteClone, {}),
    (SampleCreate, {'customer_id': 1}),
])
def test_new_requests_reject_retired_reference(schema, payload):
    with pytest.raises(ValidationError):
        schema(**payload, opportunity_id=1)


def test_lead_conversion_cannot_recreate_opportunity():
    with pytest.raises(ValidationError):
        LeadConvert(create_opportunity=True)


@pytest.mark.anyio
@pytest.mark.parametrize('method', ['POST','PATCH','DELETE','PUT'])
async def test_all_legacy_writes_gone(method):
    request = Request({'type':'http','method':method,'path':'/opportunities/1','headers':[]})
    with pytest.raises(AppError) as exc:
        await readonly_legacy_opportunity(request)
    assert exc.value.http_status == 410


@pytest.mark.anyio
async def test_http_legacy_writes_gone_customer_quote_still_works(case):
    import httpx
    from fastapi import FastAPI
    from app.core.database import get_db
    from app.core.deps import get_current_user
    from app.core.errors import register_exception_handlers
    from app.modules.opportunity.router import router as legacy_router
    from app.modules.quote.router import router as quote_router
    _, session, _, _ = case
    app = FastAPI()
    register_exception_handlers(app)
    app.include_router(legacy_router, prefix='/api/v1')
    app.include_router(quote_router, prefix='/api/v1')
    async def db():
        yield session
    app.dependency_overrides[get_db] = db
    app.dependency_overrides[get_current_user] = lambda: USER
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://isolated') as client:
        for method, path, data in [('POST','/opportunities',{}), ('PATCH','/opportunities/1',{}),
                                   ('DELETE','/opportunities/1',None), ('POST','/opportunities/1/items',{})]:
            response = await client.request(method,'/api/v1'+path,json=data)
            assert response.status_code == 410, response.text
        response = await client.post('/api/v1/quotes', json={'customer_id':1,'request_key':'http-no-opp'})
        assert response.status_code == 200, response.text
        created = response.json()['data']
        saved = await session.get(Quote, created['quote_id'])
        assert saved.customer_id == 1 and saved.opportunity_id is None
        rejected = await client.post('/api/v1/quotes',json={'customer_id':1,'opportunity_id':1})
        assert rejected.status_code == 400


@pytest.mark.anyio
async def test_direct_customer_quote_and_ai_need_no_opportunity_permission(case):
    raw, session, old_quote, _ = case
    assert not USER.has('opportunity:view')
    before = raw.scalar(select(func.count(Opportunity.id)))
    made = await quotes.create_quote(session, user=USER, customer_id=1)
    saved = await session.get(Quote, made['quote_id'])
    assert saved.customer_id == 1 and saved.opportunity_id is None
    assert old_quote.opportunity_id == 1
    assert not any('opportunit' in name for name in tools.TOOLS)
    assert tools.TOOLS['create_quote_draft'].parameters['required'] == ['customer_id']
    result = await tools.create_quote_draft(tools.ToolContext(session, USER, 1), customer_id=1)
    assert (await session.get(Quote, result['quote_id'])).opportunity_id is None
    assert raw.scalar(select(func.count(Opportunity.id))) == before


@pytest.mark.anyio
async def test_old_quote_can_supply_sample_without_legacy_permission(case):
    raw, session, quote, version = case
    await build(raw, session, version, cost='complete')
    result = await sources.load_source(session, USER, quote_version_id=version.id)
    assert result['customer_id'] == 1 and result['opportunity_id'] is None
    assert result['items'][0]['sku_id'] == 1
    assert quote.opportunity_id == 1


@pytest.mark.anyio
async def test_inquiry_with_old_link_creates_customer_quote_without_rewriting_history(case):
    raw, session, _, _ = case
    inquiry = CustomInquiry(id=41, inquiry_no='CLEAN-41', extra={'factory_price':'3'}, title='定制需求', customer_id=1,
        opportunity_id=1, quantity=10, created_by=1, version=1, status='open')
    raw.add(inquiry); raw.flush()
    approve_inquiry(raw, inquiry)
    made = await inquiries.create_quote_from_inquiry(session, inquiry=inquiry, user=USER,
        unit_cost=Decimal('3'), quoted_price=Decimal('8'))
    assert made['quote'].opportunity_id is None
    assert made['item'].inquiry_id == 41
    assert inquiry.opportunity_id == 1


@pytest.mark.anyio
async def test_repurchase_reprices_and_replays_without_new_opportunity(case):
    from app.modules.pricing.model import PriceRule
    from datetime import date
    raw, session, quote, version = case
    item = await build(raw, session, version, cost='complete')
    SalesOrderItem.__table__.create(raw.get_bind(), checkfirst=True)
    from app.modules.pricing.model import ProductCost
    raw.query(ProductCost).one().sale_price = Decimal('20')
    order = SalesOrder(id=1, order_no='REPEAT-1', customer_id=1, owner_id=1,
        quote_version_id=version.id, opportunity_id=1, currency='CNY', status='completed')
    raw.add(order)
    raw.add(SalesOrderItem(order_id=1, quote_item_id=item.id, sku_id=1, sku_snapshot='测试商品',
        quantity=2, unit_price=100, amount=200))
    raw.commit()
    payload = RepurchaseQuoteRequest(request_key='repeat-clean-1')
    before = raw.scalar(select(func.count(Opportunity.id)))
    result = await orders.repurchase(1, payload, REQUEST, USER, session)
    replay = await orders.repurchase(1, payload, REQUEST, USER, session)
    assert result == replay
    new = await session.get(Quote, result['data']['quote_id'])
    rows = await quotes.version_items(session, new.current_version_id)
    assert new.opportunity_id is None and new.status == 'draft'
    assert rows[0].quantity == 2 and rows[0].quoted_price == 20
    assert raw.scalar(select(func.count(Opportunity.id))) == before
    assert order.opportunity_id == 1


@pytest.mark.anyio
async def test_task_followon_drops_old_link_and_direct_input_rejected(case):
    _, session, _, _ = case
    result, skipped = await normalize_task_refs(session, USER,
        {'customer_id':1,'opportunity_id':1}, strict=False)
    assert result['customer_id'] == 1 and result['opportunity_id'] is None and skipped
    with pytest.raises(AppError) as exc:
        await normalize_task_refs(session, USER, {'opportunity_id':1}, strict=True)
    assert exc.value.http_status == 410


@pytest.mark.anyio
async def test_active_product_and_staff_reports_do_not_count_legacy_opportunities(case):
    from app.modules.analytics.service import product_stats, sales_user_stats
    from app.modules.opportunity.model import OpportunityItem
    from app.modules.user.model import User
    raw, session, _, _ = case
    OpportunityItem.__table__.create(raw.get_bind(), checkfirst=True)
    SalesOrderItem.__table__.create(raw.get_bind(), checkfirst=True)
    raw.add(OpportunityItem(opportunity_id=1, sku_id=1, quantity=10))
    raw.add(User(id=1, username='archived-metric', name='隔离业务员', password_hash='test'))
    raw.flush()
    assert await product_stats(session, USER) == []
    from app.modules.followup.model import FollowUp
    FollowUp.__table__.create(raw.get_bind(), checkfirst=True)
    staff = await sales_user_stats(session, USER)
    assert staff[0]['opportunity_count'] == 0


@pytest.mark.anyio
async def test_clone_old_quote_creates_customer_only_quote_and_keeps_original(case):
    from app.modules.quote.router import clone_quote
    raw, session, old, version = case
    item = await build(raw, session, version, cost='complete')
    item.opportunity_item_id = 123
    await session.flush()
    result = await clone_quote(old.id, QuoteClone(), REQUEST, USER, session)
    cloned = await session.get(Quote, result['data']['quote_id'])
    assert cloned.opportunity_id is None and cloned.customer_id == old.customer_id
    assert old.opportunity_id == 1 and item.opportunity_item_id == 123
    assert all(i.opportunity_item_id is None for i in await quotes.version_items(session, cloned.current_version_id))


@pytest.mark.anyio
async def test_custom_style_prices_are_independent(case):
    raw, session, _, _ = case
    for key, style, cost, price, margin in [
        (41, '100#', '36', '45', '0.20'),
        (42, '140#', '50.60', '65', '0.221538'),
    ]:
        inquiry = CustomInquiry(id=key, inquiry_no=f'STYLE-{key}', extra={'factory_price':cost}, title=style,
            customer_id=1, quantity=100, created_by=1, version=1, status='open')
        raw.add(inquiry)
        raw.flush()
        approve_inquiry(raw, inquiry)
        made = await inquiries.create_quote_from_inquiry(session, inquiry=inquiry, user=USER,
            unit_cost=Decimal(cost), quoted_price=Decimal(price))
        item = made['item']
        assert item.inquiry_id == key
        assert item.cost_snapshot == Decimal(cost)
        assert item.quoted_price == Decimal(price)
        assert item.profit_rate_snapshot == Decimal(margin)


@pytest.mark.anyio
async def test_deleted_code_stays_in_quote_but_cannot_supply_new_business(case):
    from app.modules.product.model import Sku
    from app.modules.quote.router import clone_quote
    raw, session, quote, version = case
    await build(raw, session, version, cost='complete')
    raw.get(Sku, 1).manual_fields = {"crm_code": None}
    raw.flush()
    with pytest.raises(AppError, match="编码已删除"):
        await sources.load_source(session, USER, quote_version_id=version.id)
    with pytest.raises(AppError, match="已删除的商品编码"):
        await clone_quote(quote.id, QuoteClone(), REQUEST, USER, session)
    assert (await quotes.version_items(session, version.id))[0].sku_code_snapshot == "COST"
