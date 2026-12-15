"""快递确认反馈：纯校正算法 + 隔离内存 SQLite 的真实保存/查询链路。"""
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from conftest import SyncSessionAsAsync, make_engine, make_user
from app.core.base import Base
from app.core.errors import AppError
from app.modules.customer.model import Customer
from app.modules.product.model import Product, Sku
from app.modules.quote.model import Quote, QuoteVersion, QuoteItem, QuoteCharge
from app.modules.pricing.model import LogisticsQuote
from app.modules.pricing.express_freight import ExpressBatchEstimateRequest, catalog, estimate_batch
from app.modules.pricing.freight_feedback import FreightFeedbackInput, apply_feedback, context_key, correction, record_feedback


def payload(**changes):
    return ExpressBatchEstimateRequest(**dict(origin='金华', province='浙江', sku_id=1,
        sku_quantity='10', packaging_mode='single', packages=[dict(label='单件',
        length_cm='10',width_cm='10',height_cm='10',weight_kg='2',package_count=10)], **changes))


def selected(result):
    return next(o for o in result['options'] if o['provider']=='金华申通')


def samples(values):
    return [dict(charge_id=i, baseline_total='25', confirmed_total=str(v)) for i,v in enumerate(values)]


@pytest.mark.parametrize('values,expected,used', [
    ([30,30], '25', False), ([30,30,30], '30', True),
    ([30,31,30,100], '30', True), ([10,30,90], '25', False),
    ([0,30,30], '25', False), ([25,25,25], '25', True),
])
def test_median_requires_three_consistent_independent_confirmations(values, expected, used):
    total, details=correction(D('25'),samples(values))
    assert total==D(expected)
    assert details['used'] is used


def test_repeated_edits_or_versions_of_same_quote_are_not_three_samples():
    rows=samples([30,30,30])
    for r in rows: r['quote_id']=7
    assert correction(D('25'),rows)[1]['sample_count']==1


def test_context_isolates_sku_quantity_route_dimensions_and_rules(monkeypatch):
    p=payload(); key=context_key(p,'金华申通')
    for field,value in [('sku_id',2),('sku_quantity',D(20)),('city','杭州'),('packaging_mode','carton')]:
        assert context_key(p.model_copy(update={field:value}),'金华申通')!=key
    assert context_key(p,'金华中通')!=key
    p.packages[0].weight_kg=D('2.1')
    assert context_key(p,'金华申通')!=key
    p=payload()
    import copy
    source=copy.deepcopy(catalog()); source['version']='next'
    monkeypatch.setattr('app.modules.pricing.freight_feedback.catalog',lambda:source)
    assert context_key(p,'金华申通')!=key


@pytest.fixture
def db():
    engine=make_engine()
    Base.metadata.create_all(engine,tables=[Product.__table__,Sku.__table__,QuoteItem.__table__,QuoteCharge.__table__,LogisticsQuote.__table__])
    with Session(engine) as raw:
        raw.add(Customer(id=1,name='隔离客户',pool_status='public'))
        raw.add(Product(id=1,name='隔离产品'))
        raw.add(Sku(id=1,product_id=1,sku_code='TEST',unit='件'))
        raw.flush()
        yield raw,SyncSessionAsAsync(raw)
    engine.dispose()


def make_charge(raw, n, *, quote_id=None, customer_id=1):
    qid=quote_id or n
    if raw.get(Quote,qid) is None:
        raw.add(Quote(id=qid,quote_no=f'Q{qid}',customer_id=customer_id,owner_id=101))
        raw.flush()
    version=QuoteVersion(id=n,quote_id=qid,version_no=n,created_at=datetime.now(UTC))
    raw.add(version); raw.flush()
    raw.add(QuoteItem(quote_version_id=n,sku_id=1,quantity=D(10)))
    charge=QuoteCharge(quote_version_id=n,charge_type='logistics',amount=D(30),currency='CNY',
        freight_payer='customer',logistics_confirmed_at=datetime.now(UTC))
    raw.add(charge);raw.flush()
    return version,charge


def feedback(version, **changes):
    p=payload()
    return FreightFeedbackInput(**dict(dict(estimate=p,provider='金华申通',source_version=catalog()['version'],
        quote_version_id=version.id,baseline_total=selected(estimate_batch(p))['total'],
        reason='carrier_confirmed'),**changes))


async def estimate_with(session, user=None):
    return selected(await apply_feedback(session,user or make_user(),payload(),estimate_batch(payload())))


@pytest.mark.anyio
async def test_three_real_saved_confirmations_correct_next_suggestion_without_compounding(db):
    raw,session=db
    baseline=selected(estimate_batch(payload()))['total']
    for n in (1,2,3):
        version,charge=make_charge(raw,n)
        result=await record_feedback(session,make_user(),version,charge,feedback(version))
        assert result['eligible']
    result=await estimate_with(session)
    assert result['total']==D('30.00')
    assert result['calibration']['baseline_total']==baseline
    assert result['calibration']['sample_count']==3
    assert selected(estimate_batch(payload()))['total']==baseline
    # 第四笔接受建议仍与原始基准比较，不能在上次修正上再乘一次。
    version,charge=make_charge(raw,4)
    await record_feedback(session,make_user(),version,charge,feedback(version))
    assert (await estimate_with(session))['total']==D('30')
    assert all(q.amount==baseline for q in raw.scalars(select(LogisticsQuote)))
    assert raw.get(QuoteCharge,1).amount==D('30')


@pytest.mark.anyio
async def test_latest_unknown_edit_invalidates_older_confirmation_and_deletion_excludes(db):
    raw,session=db
    for n in (1,2,3):
        v,c=make_charge(raw,n)
        await record_feedback(session,make_user(),v,c,feedback(v))
    assert (await estimate_with(session))['calibration']['used']
    await record_feedback(session,make_user(),v,c,feedback(v,reason='unknown'))
    result=await estimate_with(session)
    assert not result['calibration']['used'] and result['calibration']['sample_count']==2
    raw.get(Quote,1).deleted_at=datetime.now(UTC);raw.flush()
    assert (await estimate_with(session))['calibration']['sample_count']==1
    c=raw.get(QuoteCharge,2);c.amount=D(35);raw.flush()
    assert (await estimate_with(session))['calibration']['sample_count']==0


@pytest.mark.anyio
async def test_personal_customer_scope_and_90day_window(db):
    raw,session=db
    v,c=make_charge(raw,1)
    await record_feedback(session,make_user(),v,c,feedback(v))
    assert (await estimate_with(session,make_user(102)))['calibration']['sample_count']==0
    customer=raw.get(Customer,1);customer.pool_status='private';raw.flush()
    assert (await estimate_with(session))['calibration']['sample_count']==0
    customer.pool_status='public'
    row=raw.scalar(select(LogisticsQuote));row.created_at=datetime.now(UTC)-timedelta(days=91);raw.flush()
    assert (await estimate_with(session))['calibration']['sample_count']==0


@pytest.mark.anyio
async def test_revised_quote_counts_once(db):
    raw,session=db
    for n in (1,2,3):
        v,c=make_charge(raw,n,quote_id=1)
        await record_feedback(session,make_user(),v,c,feedback(v))
    result=await estimate_with(session)
    assert result['calibration']['sample_count']==1
    assert not result['calibration']['used']


@pytest.mark.anyio
@pytest.mark.parametrize('change', ['discount','zero','company','partial','manual','unknown'])
async def test_unreliable_actuals_are_saved_without_training(db,change):
    raw,session=db;v,c=make_charge(raw,1)
    f=feedback(v)
    if change=='discount': f.reason='temporary_discount'
    if change=='zero': c.amount=D(0)
    if change=='company': c.freight_payer='company'
    if change=='partial': f.estimate.sku_quantity=D(1)
    if change=='manual': f.estimate.packaging_mode='manual'
    if change=='unknown': f.reason='unknown'
    receipt=await record_feedback(session,make_user(),v,c,f)
    assert not receipt['eligible']
    assert (await estimate_with(session))['calibration']['sample_count']==0


@pytest.mark.anyio
@pytest.mark.parametrize('change', ['version','table','baseline','provider'])
async def test_stale_or_tampered_context_is_rejected_without_feedback_write(db,change):
    raw,session=db;v,c=make_charge(raw,1);f=feedback(v)
    if change=='version': f.quote_version_id=99
    if change=='table': f.source_version='old'
    if change=='baseline': f.baseline_total=D('1')
    if change=='provider': f.provider='不存在'
    with pytest.raises(AppError):
        await record_feedback(session,make_user(),v,c,f)
    assert not list(raw.scalars(select(LogisticsQuote)))


@pytest.mark.anyio
async def test_quote_charge_route_updates_same_fee_and_feedback_atomically(db):
    from app.core.audit import AuditLog
    from app.modules.quote import router
    from app.modules.quote.schema import QuoteChargeInput, QuoteChargeUpdate
    from starlette.requests import Request
    raw,session=db
    AuditLog.__table__.create(raw.get_bind(),checkfirst=True)
    version,old=make_charge(raw,1)
    # 初次带入走新增；右侧及明细的再次修改走同一 id。
    raw.delete(old);raw.flush();raw.commit()
    req=Request({'type':'http','headers':[]})
    user=make_user()
    result=await router.add_charge(version.id,QuoteChargeInput(charge_type='logistics',amount='30',
        freight_payer='customer',freight_feedback=feedback(version)),req,user,session)
    cid=result['data']['id']
    assert result['data']['freight_feedback']['eligible']
    assert version.total_amount==version.logistics_amount==D(30)
    updated=await router.update_charge(cid,QuoteChargeUpdate(amount='32',freight_feedback=feedback(version)),req,user,session)
    assert updated['data']['id']==cid
    assert version.total_amount==version.logistics_amount==D(32)
    assert len(list(raw.scalars(select(QuoteCharge))))==1
    assert len(list(raw.scalars(select(LogisticsQuote))))==2
    assert (await estimate_with(session))['calibration']['sample_count']==1
    # 费率已过期时整笔修改失败并回滚，金额与训练记录一起保留原状。
    with pytest.raises(AppError):
        await router.update_charge(cid,QuoteChargeUpdate(amount='99',
            freight_feedback=feedback(version,source_version='old')),req,user,session)
    await session.rollback()
    assert raw.get(QuoteCharge,cid).amount==D(32)
    assert len(list(raw.scalars(select(LogisticsQuote))))==2


@pytest.mark.anyio
async def test_verified_carrier_bills_only_adjust_after_three_independent_quotes(db, monkeypatch):
    from app.core.config import settings
    from app.modules.order.jst_order_store import JstOrder
    from app.modules.shipment.model import JstFreightBill, JstShipment, JstShipmentItem
    raw, session = db
    for table in (JstOrder,JstShipment,JstShipmentItem,JstFreightBill):
        table.__table__.create(raw.get_bind(),checkfirst=True)
    monkeypatch.setattr(settings,'jst_freight_start','2026-12-15')
    request = payload(city='杭州')
    request.packages[0].package_count = 1
    request.packaging_mode = 'carton'
    base = selected(estimate_batch(request))['total']
    now = datetime.now(UTC)

    async def price():
        return selected(await apply_feedback(session,make_user(),request,estimate_batch(request)))

    for i in range(1,4):
        version,charge = make_charge(raw,i)
        charge.freight_payer = 'company'
        charge.amount = D(0)
        charge.company_freight = D('99')
        raw.scalar(select(QuoteItem).where(QuoteItem.quote_version_id == i)).sku_code_snapshot = 'TEST'
        await record_feedback(session,make_user(),version,charge,
                              feedback(version,estimate=request,baseline_total=base,reason='estimate_only'))
        raw.add(JstOrder(order_id=i,ordered_at=now,synced_at=now,quote_customer_id=1,
                         quote_version_id=i,payload={'status':'Sent'}))
        raw.add(JstShipment(id=i,io_id=i,o_id=i,shop_id='1',io_date=now,
                            customer_id=1,status='Confirmed',raw={'l_id':str(i)}))
        raw.add(JstShipmentItem(id=i,shipment_id=i,ioi_id=i,sku_id='TEST',qty=10))
        raw.add(JstFreightBill(io_id=i,o_id=i,shop_id='1',tracking=str(i),amount=D('7.25'),
                               shipped_on=now.date(),checked_at=now,
                               route={'发货仓':'金华仓','系统收货省市区':'浙江省杭州市','账单物流公司':'申通快递'}))
        raw.flush()
        if i < 3:
            assert (await price())['total'] == base
    assert (await price())['total'] == D('7.25')
    assert (await price())['calibration']['source']=='bill'
    assert charge.company_freight==D(99)
    raw.get(JstFreightBill,3).amount = None
    assert (await price())['total']==base
    raw.get(JstFreightBill,3).amount = D('7.25')
    raw.get(JstFreightBill,3).route = {'发货仓':'山东仓'}
    assert (await price())['total']==base
