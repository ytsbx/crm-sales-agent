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
        return wrap(record(cost_price='12.5', sale_price='0'), record(2, autoid_wrong=5, currency='USD'))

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
