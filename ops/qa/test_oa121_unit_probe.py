from sqlalchemy import select
from app.modules.product import jst_sync
from app.modules.product.model import Sku, SkuBundleComponent
from test_product_bundles import bundle, bundles
from test_jst_product_sync import catalog, record

import pytest
from conftest import make_user
from test_shipment_board import board, row, NOW
from app.modules.order.jst_order_read import parse_page
from app.modules.order.jst_order_store import import_orders
from app.modules.shipment.service import upsert_shipment
from app.modules.oa.source_mapping import shipment_facts, MissingEvidence
from app.modules.product.jst_catalog_read import parse_page as catalog_page


@pytest.mark.anyio
@pytest.mark.parametrize('original,batch,expected', [
    ('盒', None, '盒'), (None, '箱', '箱'), (None, None, None), ('盒', '箱', 'conflict')])
async def test_historical_units(board, original, batch, expected):
    db, session = board
    raw = dict(o_id=900, shop_id=1, shop_name='线下批发', status='Sent',
               order_date='2026-12-06 10:00:00', items=[
               dict(oi_id=1, sku_id='X', qty=5, unit=original, src_combine_sku_id='B')])
    records = parse_page(dict(code=0, page_index=1, has_next=False, orders=[raw]), 1)['items']
    assert records[0]['items'][0]['bundle'] == 'B'
    await import_orders(session, records, captured_at=NOW, offline_shop_ids=set())
    await upsert_shipment(session, row(10, o_id=900, items=[
        dict(oi_id=1, ioi_id=100, sku_id='X', qty=5, unit=batch, sale_amount=100)]), now=NOW)
    db.commit()
    user = make_user(permissions=('order:view',), data_scope='all')
    if expected == 'conflict':
        with pytest.raises(MissingEvidence):
            await shipment_facts(session, user=user, order_id=900)
    else:
        facts = await shipment_facts(session, user=user, order_id=900)
        assert facts[1]['unit'] == expected


def test_bundle_catalog_is_not_unit_history():
    data = dict(page_index=1, has_next=False, datas=[dict(sku_id='B', unit='套',
                items=[dict(src_sku_id='X', qty=5, unit='件')])])
    kit = catalog_page(data, 1, kind='bundle')['records'][0]
    assert 'unit' not in kit and 'unit' not in kit['items'][0]
    assert catalog_page(data, 1, kind='sku')['records'][0]['unit'] == '套'


@pytest.mark.anyio
@pytest.mark.parametrize('kit_unit', [None, '', '套'])
async def test_new_bundle_unit_boundary(bundles, kit_unit):
    db, session = bundles
    await jst_sync.apply_records(session, [record(unit='盒', pic=None)])
    await session.commit()
    raw = bundle(pic=None, items=[dict(src_sku_id='SKU-1', qty=2, unit='包')])
    if kit_unit is not None:
        raw['unit'] = kit_unit
    page = dict(page_index=1, has_next=False, datas=[raw])
    rows = catalog_page(page, 1, kind='bundle')['records']
    assert rows[0]['items'] == [dict(src_sku_id='SKU-1', qty=2)]
    assert 'unit' not in rows[0]
    assert 'unit' not in jst_sync.normalize_record(raw, kind='bundle')
    for attempt in range(2):
        result = await jst_sync.apply_records(session, rows, kind='bundle')
        await session.commit()
        assert result['created'] == int(attempt == 0)
        db.expire_all()
        kit = db.scalars(select(Sku).where(Sku.jst_bundle_code == 'PACK-1')).one()
        child = db.scalars(select(Sku).where(Sku.sku_code == 'SKU-1')).one()
        part = db.scalars(select(SkuBundleComponent)).one()
        assert kit.unit == '' and child.unit == '盒'
        assert part.bundle_sku_id == kit.id and part.component_code == child.sku_code and part.quantity == 2
