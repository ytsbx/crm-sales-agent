"""物流试算读取产品中心包装，不更改 SKU。全部使用隔离内存库。"""

from decimal import Decimal as D

import pytest
from sqlalchemy import select

from app.modules.pricing.logistics_router import express_packaging
from app.modules.product import jst_sync
from app.modules.product.model import Sku
from test_jst_product_sync import catalog, record
from test_product_bundles import bundles, bundle

pytestmark = pytest.mark.anyio


async def test_single_uses_complete_packaging_without_mixing_dimensions(catalog):
    db, session = catalog
    await jst_sync.apply_records(session, [record(weight='2.3')])
    sku = db.scalar(select(Sku))
    sku.bulk_length, sku.bulk_width, sku.bulk_height = D('360.125'), 280, 160
    sku.express_length, sku.express_width, sku.express_height = 400, 300, 0
    sku.unit_gross_weight, sku.express_gross_weight = D('2.7'), 0
    sku.length, sku.width, sku.height = 1500, 800, 700
    sku.carton_length, sku.carton_width, sku.carton_height = 600, 400, 500
    sku.carton_qty, sku.carton_weight = 10, 32
    await session.commit()

    row = (await express_packaging(sku.id, None, session))['data']
    assert row['single_size_source'] == 'inner'
    assert (row['length_cm'], row['width_cm'], row['height_cm']) == (D('36.0125'), 28, 16)
    assert row['weight_kg'] == D('2.7') and row['single_weight_source'] == 'unit'
    assert row['sku_weight_kg'] == D('2.3')
    assert row['carton_qty'] == 10
    assert row['carton'] == dict(length_cm=60, width_cm=40, height_cm=50, weight_kg=32)

    sku.express_height, sku.express_gross_weight = 180, D('2.8')
    await session.commit()
    row = (await express_packaging(sku.id, None, session))['data']
    assert row['single_size_source'] == 'express'
    assert (row['length_cm'], row['width_cm'], row['height_cm']) == (40, 30, 18)
    assert row['weight_kg'] == D('2.8') and row['single_weight_source'] == 'express'

    sku.bulk_width, sku.express_length = None, -1
    sku.unit_gross_weight, sku.express_gross_weight = None, -1
    await session.commit()
    row = (await express_packaging(sku.id, None, session))['data']
    assert row['single_size_source'] is row['single_weight_source'] is None
    assert row['length_cm'] is row['width_cm'] is row['height_cm'] is row['weight_kg'] is None
    assert row['sku_weight_kg'] == D('2.3')


async def test_linked_and_bundle_packaging_do_not_borrow_weight_or_persist(bundles):
    db, session = bundles
    await jst_sync.apply_records(session, [
        record(name='蓝鲸浴桶', weight='2.3'), record(2, name='普通浴袋', weight='0.1'),
        record(3, name='蓝鲸浴桶'),
    ])
    await jst_sync.apply_records(session, [bundle(items=[
        {'src_sku_id': 'SKU-1', 'qty': 1}, {'src_sku_id': 'SKU-2', 'qty': 2},
    ])], kind='bundle')
    source, _, linked, kit = db.scalars(select(Sku).order_by(Sku.id)).all()
    source.bulk_length, source.bulk_width, source.bulk_height = 680, 260, 100
    source.carton_length, source.carton_width, source.carton_height = 700, 550, 560
    source.carton_qty, source.carton_weight, source.unit_gross_weight = 10, 30, 3
    linked.bulk_length, linked.bulk_width, linked.bulk_height = 680, 260, 100
    linked.carton_length, linked.carton_width, linked.carton_height, linked.carton_qty = 700, 550, 560, 10
    linked.manual_fields = {'packing_frozen': ['bulk', 'carton', 'carton_qty']}
    await session.commit()

    for sku, net in ((linked, None), (kit, D('2.5'))):
        row = (await express_packaging(sku.id, None, session))['data']
        assert row['single_size_source'] == 'inner' and row['length_cm'] == 68
        assert row['carton_qty'] == 10 and row['carton']['width_cm'] == 55
        assert row['weight_kg'] is row['carton']['weight_kg'] is None
        assert row['carton_options'] == []
        assert row['computed_net_kg'] == net
        if sku is kit:
            assert sku.bulk_length is sku.carton_qty is None
        else:
            assert sku.bulk_length==680 and sku.carton_qty==10
    assert not db.dirty

    kit.manual_fields = {'fields': {'bulk_length': {}}}
    await session.commit()
    cleared = (await express_packaging(kit.id, None, session))['data']
    assert cleared['single_size_source'] == 'inner' and cleared['length_cm'] == 68
    assert kit.bulk_length is None and not db.dirty


async def test_multiple_cartons_require_manual_choice(catalog):
    db, session = catalog
    await jst_sync.apply_records(session, [record(i) for i in (1, 2, 3)])
    first, second, target = db.scalars(select(Sku).order_by(Sku.id)).all()
    for sku in (first, second, target):
        sku.bulk_length, sku.bulk_width, sku.bulk_height = 300, 200, 100
    first.carton_length, first.carton_width, first.carton_height, first.carton_qty = 600, 400, 300, 10
    second.carton_length, second.carton_width, second.carton_height, second.carton_qty = 700, 450, 320, 12
    await session.commit()
    row = (await express_packaging(target.id, None, session))['data']
    assert row['carton_qty'] is None and all(value is None for value in row['carton'].values())
    assert row['carton_options'] == [
        dict(length_cm=60, width_cm=40, height_cm=30, carton_qty=10),
        dict(length_cm=70, width_cm=45, height_cm=32, carton_qty=12),
    ]
    target.carton_qty = 7
    await session.commit()
    conflict = (await express_packaging(target.id, None, session))['data']
    assert conflict['carton_options'] == [] and conflict['carton']['length_cm'] is None
    assert conflict['carton_qty'] == 7
