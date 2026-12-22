from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from decimal import Decimal
import json
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from app.modules.product import jst_catalog_review as review
from app.modules.product.jst_catalog_read import checked_catalog
from app.modules.product.jst_sync import apply_records
from app.modules.product.model import Sku
from app.modules.pricing.model import ProductCost
from test_jst_product_sync import catalog, record
from test_product_bundles import bundles, bundle


def wrap(*records, kind='sku'):
    return checked_catalog(dict(issuccess=True, code=0, page_index=1, page_count=1,
                                data_count=len(records), has_next=False, datas=list(records)), kind)


@pytest.mark.anyio
async def test_catalog_review_reads_whole_price_never_writes(bundles):
    db, session = bundles
    await apply_records(session, [record(cost_price='12.00'), record(2), record(3)])
    await apply_records(session, [bundle()], kind='bundle')
    await session.commit()

    @asynccontextmanager
    async def sessions():
        yield session

    async def read(codes, kind):
        if kind == 'bundle':
            return wrap(bundle(cost_price='80.01', sale_price=None, private='x'), kind=kind)
        return wrap(record(cost_price='12.5', sale_price='0'), record(2, currency='USD'))

    report = await review.scan(sessions, read)
    by_code = {r['code']:r for r in report['details']}
    assert by_code['PACK-1']['cost_price'] == dict(crm=None, jst=Decimal('80.01'), state='missing')
    assert by_code['PACK-1']['sale_price']['state'] == 'empty'
    assert by_code['PACK-1']['market_price']['state'] == 'absent'
    assert by_code['SKU-1']['cost_price']['state'] == 'different'
    assert by_code['SKU-1']['sale_price']['jst'] == 0
    assert by_code['SKU-2']['error'] == 'non_cny'
    assert by_code['SKU-3']['error'] == 'not_returned'
    assert db.scalars(select(ProductCost.factory_cost)).all() == [Decimal('12')]
    assert all(s.status=='active' for s in db.scalars(select(Sku)))
    assert not db.dirty and not db.new and not db.deleted
    assert 'private' not in wrap(bundle(private='x'), kind='bundle')[0]['catalog']


@pytest.mark.anyio
async def test_weekly_field_change_and_failure(tmp_path,monkeypatch):
    scanner=AsyncMock(return_value={'totals':{'sku':1}})
    now=datetime(2026,12,21,2,40)
    await review.review(directory=tmp_path,now=now,scanner=scanner)
    await review.review(directory=tmp_path,now=now+timedelta(days=6),scanner=scanner)
    assert scanner.await_count==1
    await review.review(directory=tmp_path,now=now+timedelta(days=7),scanner=scanner)
    assert scanner.await_count==2
    monkeypatch.setattr(review,'signature',lambda:'new')
    scanner.side_effect=ValueError
    with pytest.raises(ValueError):
        await review.review(directory=tmp_path,now=now+timedelta(days=7),scanner=scanner)
    assert json.loads((tmp_path/'latest.json').read_text())['version']!='new'
    scanner.side_effect=None
    await review.review(directory=tmp_path,now=now+timedelta(days=7),scanner=scanner)
    assert scanner.await_count==4


@pytest.mark.anyio
async def test_sync_replay_protects_stale_prices_and_disabled(bundles):
    db, session = bundles
    await apply_records(session, [record(cost_price='12',sale_price='8',market_price='15'),
                                  record(2),record(3),record(4),record(5),record(6)])
    await apply_records(session, [bundle()], kind='bundle')
    await session.commit()

    @asynccontextmanager
    async def sessions():
        yield session

    async def read(codes, kind):
        if kind == 'bundle':
            return wrap(bundle(cost_price='77.6',sale_price='100042.5000'),kind='bundle')
        return wrap(record(cost_price=0),record(2,enabled=0,cost_price=123),record(3,cost_price='-10'),
                    record(4,cost_price='1.23456'),record(5,currency='USD',sale_price=123),
                    record(6,cost_price=5))

    report=await review.scan(sessions,read)
    row6=db.scalar(select(Sku).where(Sku.sku_code=='SKU-6'))
    row6.jst_id='999'
    db.commit()
    counts=await review.update_prices(report,sessions)
    assert counts==dict(updated=2,conflict=1,cost_price=2,sale_price=1)
    prices={sku.sku_code:p for sku,p in db.execute(select(Sku,ProductCost).join(ProductCost,ProductCost.sku_id==Sku.id))}
    assert set(prices)=={'PACK-1','SKU-1'}
    assert prices['SKU-1'].factory_cost==0 and prices['SKU-1'].sale_price==8 and prices['SKU-1'].market_price==15
    assert prices['PACK-1'].sale_price==Decimal('100042.5') and prices['PACK-1'].factory_cost==Decimal('77.6')
    assert not await review.update_prices(await review.scan(sessions,read),sessions)


@pytest.mark.anyio
async def test_stale_report_does_not_overwrite_new_price(catalog):
    db,session=catalog
    await apply_records(session,[record(cost_price=12)])
    await session.commit()

    @asynccontextmanager
    async def sessions():
        yield session

    report=await review.scan(sessions,AsyncMock(return_value=wrap(record(cost_price=18))))
    await apply_records(session,[record(cost_price=22)])
    await session.commit()
    assert await review.update_prices(report,sessions)==dict(conflict=1)
    assert db.scalar(select(ProductCost.factory_cost))==22
