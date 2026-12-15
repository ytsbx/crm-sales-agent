from uuid import uuid4

import pytest
from pydantic import ValidationError
from starlette.requests import Request

from app.core.audit import AuditLog
from app.core.errors import AppError
from app.modules.pricing.freight_inquiry import Inquiry, Route, recent, save
from app.modules.pricing.logistics import get_quote_or_404
from conftest import make_user
from test_freight_feedback import db  # noqa: F401


def sample(**kw):
    return Inquiry(**dict(dict(request_id=uuid4(), sku_id=1, quantity='30', packages=3,
                              origin='山东', province='广东', city='深圳', volume='3.500001',
                              provider='三志', amount='480.00', currency='CNY'), **kw))


@pytest.mark.parametrize('changes', [
    dict(city='金华'), dict(currency='USD'), dict(provider=' '), dict(volume='0'),
    dict(amount='-1'), dict(packages=0), dict(amount='1.001'), dict(reference=[500,400])
])
def test_invalid(changes):
    with pytest.raises(ValidationError):
        sample(**changes)


@pytest.mark.anyio
async def test_personal_history_and_retry(db):
    raw, session = db
    AuditLog.__table__.create(raw.get_bind(), checkfirst=True)
    user = make_user()
    req = Request({'type':'http','headers':[]})
    body = sample()
    route = Route(**body.model_dump(include=set(Route.model_fields)))
    item = (await save(body, req, user, session))['data']
    assert item['volume']=='3.500001' and item['amount']=='480.00'
    assert (await save(body, req, user, session))['data']==item
    with pytest.raises(AppError):
        await save(sample(request_id=body.request_id,amount='500'), req, user, session)
    with pytest.raises(AppError):
        await get_quote_or_404(session, item['id'])
    assert not (await recent(route, make_user(102), session))['data']
    assert not (await recent(route.model_copy(update={'origin':'金华'}), user, session))['data']
    assert (await recent(route, user, session))['data']==[item]
    await save(sample(reference=[450,550],amount=0),req,user,session)
    latest = (await recent(route,user,session))['data'][0]
    assert latest['amount']=='0.00' and latest['reference']==[450,550]


@pytest.mark.parametrize("fields", [
    dict(gross_kg="0", weight_source="manual"),
    dict(gross_kg="-1", weight_source="manual"),
    dict(gross_kg="0.0001", weight_source="manual"),
    dict(weight_source="packaging"), dict(gross_kg="3", weight_source="bill"),
])
def test_invalid_gross(fields):
    with pytest.raises(ValidationError):
        sample(**fields)


@pytest.mark.anyio
async def test_gross_history(db):
    raw, session = db
    AuditLog.__table__.create(raw.get_bind(), checkfirst=True)
    user = make_user()
    req = Request({'type':'http','headers':[]})
    for fields in ({}, dict(gross_kg="87.7", weight_source="packaging"), dict(gross_kg="89", weight_source="manual")):
        body = sample(**fields)
        await save(body, req, user, session)
    route = Route(**body.model_dump(include=set(Route.model_fields)))
    records = (await recent(route,user,session))['data']
    assert [(x["gross_kg"],x["weight_source"]) for x in records] == [
        ("89","manual"), ("87.7","packaging"), (None,None)]


def test_offline_inquiry_split():
    from datetime import date
    from scripts.check_inquiry_weight import compare
    cut = date(2026,10,1)
    rows = []
    for day, weights in [('2026-09-01',[30,80,300,400]),('2026-10-01',[50,350])]:
        for w in weights:
            q = sample(volume=1,gross_kg=w,weight_source='manual',amount=max(200,w))
            rows.append((day,q.model_dump_json()))
    rows.extend([rows[0],('2026-09-01',sample().model_dump_json()),
                 ('2026-10-01',sample(provider='安能').model_dump_json())])
    r, other = compare(rows,cut)
    assert (r['train'],r['test'],r['missing_weight']) == (4,2,1)
    assert float(r['candidate_divisor']) == 5000 and float(r['combined_mae']) == 0
    assert 'candidate_divisor' not in other
    assert 'candidate_divisor' not in next(compare(rows[:5],cut))


def simulated_rows():
    from datetime import datetime
    from decimal import Decimal
    from types import SimpleNamespace
    return [SimpleNamespace(provider="三志", created_at=datetime(2026,1,i+1),
                            raw_data=dict(volume=str(v),gross_kg="50",reference=[0,50]),
                            amount=Decimal(v*100)) for i,v in enumerate([1,2,3]*3)]


def test_rates_no_extrapolation_or_unconditional_adjustment():
    from decimal import Decimal as D
    from app.modules.pricing.inquiry_rates import analyze
    rows = simulated_rows()
    got = analyze(rows,D(2),D(50),[90,120])
    assert got["recommended"]=="volume" and got["adjusted"]==["185.00","215.00"]
    assert got["tested"]==3 and got["mae"]["volume"]=="0.00"
    assert analyze(rows,D(4),D(50))["volume"] is None
    assert analyze(rows[:8],D(2),D(50))["recommended"] is None
    for row in rows:
        row.raw_data["reference"]=[row.amount-1,row.amount+1]
    assert "adjusted" not in analyze(rows,D(2),D(50),[90,120])
    rows[-1].raw_data["gross_kg"]="100"
    assert analyze(rows,D(2),D(50))["recommended"] is None
    for row in rows:
        row.raw_data["gross_kg"]=None
    result=analyze(rows,D(2),D(50))
    assert result["volume"] and result["gross_kg"] is None and result["recommended"] is None


@pytest.mark.anyio
async def test_departments_and_comparison(db,monkeypatch):
    from app.modules.pricing import freight_inquiry as service
    from app.modules.pricing.model import LogisticsQuote
    from sqlalchemy import select
    raw,session=db
    AuditLog.__table__.create(raw.get_bind(),checkfirst=True)
    req=Request({'type':'http','headers':[]})
    for i, row in enumerate(simulated_rows()):
        entry=sample(volume=row.raw_data["volume"], gross_kg=50, weight_source="manual",amount=row.amount)
        result=await save(entry,req,make_user(102),session)
        raw.get(LogisticsQuote,result['data']['id']).created_at=row.created_at
        raw.commit()
    query=service.Comparison(sku_id=1,origin="山东",province="广东",city="深圳",volume=2,gross_kg=50)
    assert not (await service.compare_prices(query,make_user(),session))["data"]
    assert (await service.compare_prices(query,make_user(data_scope='all'),session))["data"][0]["recommended"]=="volume"
    async def owners(s,u):
        return [101,102]
    monkeypatch.setattr(service,"scoped_owner_ids",owners)
    shared=(await recent(query,make_user(),session))["data"]
    assert len(shared)==5 and all(r["shared"] for r in shared)
    assert (await service.evaluate_snapshot(session))["validated"]==1
    assert len(list(raw.scalars(select(LogisticsQuote))))==9


@pytest.mark.anyio
async def test_local_schedule(monkeypatch):
    from apscheduler.schedulers.asyncio import AsyncIOScheduler
    from app.core import scheduler as module
    from app.modules.pricing.freight_inquiry import inquiry_jobs
    fake=AsyncIOScheduler(timezone='Asia/Shanghai')
    fake.start(paused=True)
    monkeypatch.setattr(module,'scheduler',fake)
    monkeypatch.setattr(module.settings,'scheduler_enabled',True)
    try:
        async with inquiry_jobs(None):
            assert fake.get_job('freight_inquiry_evaluation')
        assert not fake.get_jobs()
    finally:
        fake.shutdown()


@pytest.mark.anyio
async def test_optional_quote_trial_without_dimensions(db):
    raw, session = db
    AuditLog.__table__.create(raw.get_bind(), checkfirst=True)
    user = make_user()
    req = Request({'type':'http','headers':[]})
    body = sample(volume=None, packages=None, quote_trial={'mode':'carton','packing':[]})
    item = (await save(body, req, user, session))['data']
    assert item['volume'] is None and item['packages'] is None
    assert (await save(body, req, user, session))['data'] == item
    trial = dict(mode='single', packing=[dict(package_count=30,length_cm='20',weight_kg='1.2')])
    with pytest.raises(ValidationError):
        sample(packages=1, quote_trial=trial)
    result = await save(sample(packages=30, volume=None, quote_trial=trial, gross_kg=36, weight_source='packaging'), req, user, session)
    assert result['data']['gross_kg']=='36'
