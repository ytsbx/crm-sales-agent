from contextlib import asynccontextmanager
from datetime import UTC, datetime
from decimal import Decimal

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.audit import AuditLog
from app.modules.settings.model import DictionaryItem
from app.modules.integration.model import ExternalSyncWatermark
from app.modules.product.model import (
    JstWritebackJob,
    Product,
    ProductNameChange,
    Sku,
    SkuIdentitySource,
    SkuFieldAuthority,
    SkuMasterVersion,
)
from app.modules.pricing.model import ProductCost
from app.modules.product import jst_sync as sync
from app.modules.product.field_overrides import has_manual_override, mark_manual_override
from app.modules.product.schema import SkuCreate
from app.modules.product.jst_catalog_read import parse_page
from app.modules.product.service import serialize_sku
from conftest import make_engine, SyncSessionAsAsync
from conftest import make_user


@pytest.fixture
def catalog():
    engine = make_engine()
    for model in (DictionaryItem, Product, ProductNameChange, Sku, SkuIdentitySource, SkuFieldAuthority, SkuMasterVersion, ExternalSyncWatermark, AuditLog, ProductCost, JstWritebackJob):
        model.__table__.create(engine, checkfirst=True)
    with Session(engine, expire_on_commit=False) as db:
        yield db, SyncSessionAsAsync(db)
    engine.dispose()


def record(uid=1, **values):
    return {'autoid':uid, 'sku_id':f'SKU-{uid}', 'i_id':'STYLE-A', 'enabled':1,
            'name':f'商品{uid}', 'pic':'https://example.org/image.png', **values}


@pytest.mark.anyio
async def test_import_replay_and_three_field_allowlist_preserve_manual_data(catalog):
    db, session = catalog
    raw = record(cost_price='999', sale_price='999', unit='箱', weight=999, category='不应导入',
                 brand='不应导入', carton_extra_labor_cost='99.99', item_type='半成品')
    assert (await sync.apply_records(session, [raw]))['created'] == 1
    await session.commit()
    sku = db.scalars(select(Sku)).one()
    product = db.scalars(select(Product)).one()
    assert sku.unit == '箱' and sku.weight == Decimal('999') and sku.carton_extra_labor_cost is None
    assert product.name == '款式 STYLE-A'
    assert sku.source_image_url == raw['pic']
    price = db.scalars(select(ProductCost)).one()
    assert price.sku_id == sku.id
    assert price.factory_cost == Decimal('999') and price.sale_price == Decimal('999')
    assert price.cost_complete is True
    sku.weight, sku.carton_extra_labor_cost = Decimal('0.555'), Decimal('12.34')
    sku.outer_carton_code, sku.specification = 'CARTON-1', '手工规格'
    product.knowledge = '手工销售知识'
    await session.commit()
    changed = record(sku_id='RENAMED', name='来源新名称', pic='https://example.org/new.png', **{'cost_price':1})
    # 名称差异 + 价格变化都会计入 updated
    assert (await sync.apply_records(session, [changed]))['updated'] == 2
    await session.commit()
    # 没有人工维护标记，聚水潭改名直接覆盖。
    assert sku.sku_code == 'RENAMED' and sku.name == '来源新名称'
    assert db.scalars(select(ProductNameChange)).all() == []
    assert sku.weight == Decimal('0.555') and sku.carton_extra_labor_cost == Decimal('12.34')
    assert sku.outer_carton_code == 'CARTON-1' and sku.specification == '手工规格'
    assert product.knowledge == '手工销售知识'
    # 聚水潭只回传 cost_price 时，不能把已有的 sale_price 清空
    assert price.factory_cost == Decimal('1') and price.sale_price == Decimal('999')
    assert db.scalars(select(SkuIdentitySource).where(SkuIdentitySource.external_code=='SKU-1')).one().superseded_by_code == 'RENAMED'
    assert (await sync.apply_records(session,[changed])) == {'created':0,'updated':0,'skipped':0}
    await session.commit()
    assert len(db.scalars(select(Sku)).all()) == 1


@pytest.mark.anyio
async def test_weight_from_jst_ignores_old_override(catalog):
    db, session = catalog
    await sync.apply_records(session, [record(weight='3.8')])
    await session.commit()
    sku = db.scalars(select(Sku)).one()
    assert sku.weight == Decimal('3.800')
    assert sku.unit_net_weight == Decimal('3.800')
    sku.unit_gross_weight = Decimal('4.500')
    sku.carton_weight = Decimal('20.000')

    mark_manual_override(sku, 'weight', user_id=9)
    await session.commit()
    result = await sync.apply_records(session, [record(weight='3.9')])
    await session.commit()
    assert result == {'created': 0, 'updated': 1, 'skipped': 0}
    assert sku.weight == sku.unit_net_weight == Decimal('3.900')
    assert not db.scalars(select(ProductNameChange)).all()

    assert (await sync.apply_records(session, [record(weight='4.0')]))['updated'] == 1
    await session.commit()
    assert sku.weight == Decimal('4.000')
    assert sku.unit_net_weight == Decimal('4.000')
    assert (await sync.apply_records(session, [record(weight=''), record()]))['updated'] == 0
    assert sku.unit_net_weight == Decimal('4.000')
    assert (sku.unit_gross_weight, sku.carton_weight) == (Decimal('4.500'), Decimal('20.000'))


@pytest.mark.anyio
async def test_invalid_or_missing_weight_does_not_block_catalog_page(catalog):
    db, session = catalog
    result = await sync.apply_records(session, [
        record(2, weight='0'), record(3, weight='abc'), record(4, weight=None),
    ])
    await session.commit()
    assert result == {'created': 3, 'updated': 0, 'skipped': 0}
    assert all(sku.weight is None for sku in db.scalars(select(Sku)).all())


@pytest.mark.anyio
async def test_grouping_nonfinished_goods_and_disabled_records(catalog):
    db, session = catalog
    result = await sync.apply_records(session, [record(),record(2,item_type='半成品'),record(3,enabled=-1)])
    await session.commit()
    assert result == {'created':3,'updated':0,'skipped':0}
    assert len(db.scalars(select(Product)).all()) == 1
    assert len(db.scalars(select(Sku)).all()) == 3


@pytest.mark.anyio
async def test_deleted_code_collision_does_not_restore_or_merge(catalog):
    db, session = catalog
    parent = Product(name='旧产品');db.add(parent);db.flush()
    db.add(Sku(product_id=parent.id,sku_code='SKU-1',deleted_at=datetime.now(UTC)))
    db.commit()
    with pytest.raises(ValueError,match='编码'):
        await sync.apply_records(session,[record()])
    await session.rollback()
    assert db.scalars(select(Sku)).one().deleted_at is not None


@pytest.mark.parametrize('values', [{'name':''},{'autoid':None}])
def test_invalid_source_is_not_silently_accepted(values):
    with pytest.raises(ValueError):sync.normalize_record(record(**values))


@pytest.mark.parametrize('wrapped',[False,True])
def test_gateway_envelopes_and_sensitive_fields_are_filtered(wrapped):
    data={'page_index':2,'has_next':False,'datas':[record(cost_price='999.99',sale_price='12',weight='3.8')]}
    result=parse_page({'data':data} if wrapped else data,2)
    assert result['page']==2 and result['has_next'] is False
    assert set(result['records'][0])=={'autoid','sku_id','i_id','name','pic','pic_big','enabled','cost_price','sale_price','weight'}
    assert result['records'][0]['weight']=='3.8'


def test_missing_or_repeated_pagination_is_not_treated_as_empty_success():
    for data in ({}, {'page_index':1,'has_next':False,'datas':[]},
                 {'page_index':2,'has_next':True,'datas':[]}):
        with pytest.raises(ValueError):parse_page(data,2)


@pytest.mark.anyio
async def test_jst_specification_refreshes_existing_value_and_preserves_on_blank(catalog):
    db, session = catalog
    await sync.apply_records(session, [record()])
    rows = parse_page({'page_index': 1, 'has_next': False, 'datas': [record(properties_value=' 65*50CM ')]}, 1)['records']
    assert (await sync.apply_records(session, rows))['updated'] == 1
    await session.commit()
    sku = db.scalars(select(Sku)).one()
    assert sku.specification == '65*50CM'
    mark_manual_override(sku, 'specification', user_id=9)
    await session.commit()
    updated = record(properties_value=' 70*50CM ')
    assert (await sync.apply_records(session, [updated]))['updated'] == 1
    await session.commit()
    assert sku.specification == '70*50CM'
    assert (await sync.apply_records(session, [updated, record(), record(properties_value='  ')]))['updated'] == 0
    await session.commit()
    assert sku.specification == '70*50CM'


@pytest.mark.anyio
async def test_jst_catalog_sku_color_and_unit_follow_source(catalog):
    db, session = catalog
    initial = record(color='蓝色', short_name=' 小号 ', unit=' 一个 ')
    page = parse_page({'page_index': 1, 'has_next': False, 'datas': [initial]}, 1)
    assert 'short_name' not in page['records'][0]
    assert (await sync.apply_records(session, page['records']))['created'] == 1
    await session.commit()
    sku = db.scalars(select(Sku)).one()
    product = db.get(Product, sku.product_id)
    product.short_name = '款式简称'
    mark_manual_override(sku, 'material', user_id=9)
    await session.commit()
    assert (sku.color, sku.unit) == ('蓝色', '个')

    changed = record(color='绿色', short_name='中号', unit='套')
    assert (await sync.apply_records(session, [changed]))['updated'] == 1
    await session.commit()
    assert (await sync.apply_records(session, [
        changed, record(), record(color=' ', short_name=None, unit='无' * 17),
    ]))['updated'] == 0
    db.expire(sku)
    payload = serialize_sku(sku)
    assert (payload['color'], payload['unit']) == ('绿色', '套')
    assert 'jst_short_name' not in payload
    assert product.short_name == '款式简称'
    assert has_manual_override(sku, 'material')


def test_jst_bundle_does_not_adopt_regular_sku_fields():
    bundle = record(color='绿色', short_name='中号', unit='套', items=[])
    data = {'page_index': 1, 'has_next': False, 'datas': [bundle]}
    rows = parse_page(data, 1, kind='bundle')['records']
    normalized = sync.normalize_record(bundle, kind='bundle')
    for field in ('color', 'unit'):
        assert field not in rows[0]
        assert field not in normalized


@pytest.mark.anyio
async def test_jst_sku_remark_is_independent_and_respects_missing_source_field(catalog):
    db, session = catalog
    await sync.apply_records(session, [record()])
    sku = db.scalars(select(Sku)).one()
    product = db.get(Product, sku.product_id)
    product.remark = '产品备注'
    await session.commit()

    source = {'page_index': 1, 'has_next': False, 'datas': [record(remark=' SKU 分规格说明 ')]}
    rows = parse_page(source, 1)['records']
    assert (await sync.apply_records(session, rows))['updated'] == 1
    await session.commit()
    assert sku.jst_remark == 'SKU 分规格说明'
    assert product.remark == '产品备注'

    await sync.apply_records(session, [record()])
    assert sku.jst_remark == 'SKU 分规格说明'
    await sync.apply_records(session, [record(remark=None)])
    assert sku.jst_remark is None
    assert product.remark == '产品备注'


@pytest.mark.parametrize('field', ['unit_package_volume','carton_length','carton_width','carton_height','carton_weight'])
def test_manual_packaging_constraints_and_exact_cost(field):
    with pytest.raises(ValueError):SkuCreate.model_validate({'name':'x',field:'-1'})
    assert SkuCreate.model_validate({field:'1.23'}).model_dump()[field] == Decimal('1.23')


@pytest.mark.anyio
async def test_page_failure_keeps_checkpoint_and_retry_replays_without_duplicates(catalog, monkeypatch):
    db, session = catalog
    @asynccontextmanager
    async def sessions():
        try:
            yield session
        except BaseException:
            await session.rollback()
            raise
    monkeypatch.setattr(sync.settings,'jst_product_initial_since','2026-12-01 00:00:00')
    now=datetime(2026,12,5,2,tzinfo=UTC)
    async def broken(begin,end,page):
        if page==2:raise ValueError('模拟第二页失败')
        return {'records':[record()], 'has_next':True}
    with pytest.raises(ValueError,match='第二页'):
        await sync.run_sync(sessions=sessions,reader=broken,max_pages=2,now=now,image_checker=None)
    cursor=db.scalars(select(ExternalSyncWatermark)).one()
    assert cursor.page_no==2 and cursor.watermark is None and cursor.status=='failed'
    async def resume(begin,end,page):
        assert page==2
        return {'records':[record(2)],'has_next':False}
    await sync.run_sync(sessions=sessions,reader=resume,max_pages=1,now=now,image_checker=None)
    assert cursor.status=='idle' and cursor.page_no==1 and cursor.watermark
    assert len(db.scalars(select(Sku)).all())==2


@pytest.mark.anyio
async def test_future_checkpoint_finishes_without_querying_or_failing_lease(catalog, monkeypatch):
    db, session = catalog
    @asynccontextmanager
    async def sessions():
        try:
            yield session
        except BaseException:
            await session.rollback()
            raise
    monkeypatch.setattr(sync.settings, 'jst_product_initial_since', '2026-12-06 00:00:00')
    async def reader(*args):raise AssertionError('future range must not be queried')
    result=await sync.run_sync(sessions=sessions,reader=reader,now=datetime(2026,12,5,tzinfo=UTC),image_checker=None)
    cursor=db.scalars(select(ExternalSyncWatermark)).one()
    assert result['pages']==0 and cursor.status=='idle' and cursor.last_error is None


@pytest.mark.anyio
async def test_api_permissions_and_synced_product_read_only(catalog, monkeypatch):
    import httpx
    from fastapi import FastAPI
    from app.core.database import get_db
    from app.core.deps import get_current_user
    from app.core.errors import register_exception_handlers
    from app.core.jsonio import DecimalJSONResponse
    from app.modules.product.router import router
    import app.core.scheduler as jobs
    db, session = catalog
    await sync.apply_records(session,[record()]);await session.commit()
    sku=db.scalars(select(Sku)).one();product=db.scalars(select(Product)).one()
    app=FastAPI(default_response_class=DecimalJSONResponse);app.include_router(router);register_exception_handlers(app)
    app.dependency_overrides[get_db]=lambda:session
    app.dependency_overrides[get_current_user]=lambda:make_user(101,roles=('salesperson',),permissions=('product:view',))
    calls=[]
    async def fake_job():
        assert not db.in_transaction(), 'request connection must be released before background work'
        calls.append(True)
    monkeypatch.setattr(jobs,'run_jst_product_sync_job',fake_job)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://test') as client:
        response=await client.get('/product-sync/jst')
        assert response.status_code==200 and response.json()['data']['products_imported']==1
        assert (await client.post('/product-sync/jst/run')).status_code==403
        assert calls==[]
        app.dependency_overrides[get_current_user]=lambda:make_user(101,roles=('salesperson',),permissions=('product:view','product:manage'))
        assert (await client.patch(f'/skus/{sku.id}',json={'name':'不允许覆盖来源名称'})).status_code==409
        assert (await client.patch(f'/skus/{sku.id}',json={'sku_code':'MANUAL'})).status_code==409
        assert (await client.patch(f'/skus/{sku.id}', json={'color': '红色'})).status_code == 409
        assert (await client.patch(f'/skus/{sku.id}', json={'unit': '箱'})).status_code == 409
        assert (await client.patch(f'/skus/{sku.id}', json={'unit_net_weight': '1.100'})).status_code == 409
        assert (await client.patch(f'/products/{product.id}',json={'name':'商品通用名称'})).status_code==409
        result=await client.patch(f'/skus/{sku.id}',json={'weight':'0.123','outer_carton_code':'BOX-1'})
        assert result.status_code==409
        assert sku.carton_extra_labor_cost is None and sku.outer_carton_code is None
        assert not sku.manual_fields and not product.manual_fields
        local_edit = await client.patch(f'/skus/{sku.id}', json={'carton_qty': 24, 'unit_gross_weight': '1.250', 'material_attributes': {'pvc_thickness': 0.3}})
        assert local_edit.status_code == 200
        assert sku.carton_qty == 24
        assert local_edit.json()['data']['material_attributes'] == {'pvc_thickness': 0.3}
        await sync.apply_records(session, [record(color='蓝色', short_name='蓝款', unit='一个', weight='1.100')])
        await session.commit()
        detail = await client.get(f'/skus/{sku.id}')
        assert detail.status_code == 200
        synced = detail.json()['data']
        assert (synced['color'], synced['unit']) == ('蓝色', '个')
        assert 'jst_short_name' not in synced
        assert Decimal(str(synced['unit_net_weight'])) == Decimal('1.100')
        assert sku.unit_net_weight == Decimal('1.100')
        assert sku.material_attributes == {'pvc_thickness': 0.3}
        assert (await client.get('/product-writebacks')).status_code == 404
        assert (await client.post('/product-writebacks/1/retry')).status_code == 404
        assert (await client.post('/product-sync/jst/run')).status_code==200
        assert calls==[True]


@pytest.mark.anyio
async def test_parent_name_is_independent_of_sku_color_and_size(catalog):
    db, session = catalog
    await sync.apply_records(session, [record(name='坐垫52cm粉红'), record(2,name='坐垫52cm黄色')])
    await session.commit()
    parent=db.scalars(select(Product)).one()
    assert parent.name == '款式 STYLE-A'
    parent.name='猫窝坐垫'
    await session.commit()
    await sync.apply_records(session, [record(name='坐垫52cm粉红新版'), record(3,name='坐垫63cm图案')])
    await session.commit()
    assert parent.name == '猫窝坐垫'
    # 没有人工维护标记时，聚水潭修改 SKU 名直接覆盖。
    local_sku = db.scalars(select(Sku).where(Sku.jst_id=='1')).one()
    assert local_sku.name == '坐垫52cm粉红新版'
    assert db.scalars(select(ProductNameChange)).all() == []
    assert db.scalars(select(Sku).where(Sku.jst_id=='3')).one().product_id==parent.id


@pytest.mark.anyio
async def test_jst_enabled_follows_source_after_legacy_override(catalog):
    db, session = catalog
    await sync.apply_records(session, [record(enabled=1)])
    await session.commit()
    sku = db.scalars(select(Sku)).one()
    mark_manual_override(sku, 'jst_enabled', user_id=9)
    await session.commit()

    assert (await sync.apply_records(session, [record(enabled=0)]))['updated'] == 1
    await session.commit()
    assert sku.jst_enabled == 0 and sku.status == 'disabled'
    assert (await sync.apply_records(session, [record(enabled=1)]))['updated'] == 1
    await session.commit()
    assert sku.jst_enabled == 1 and sku.status == 'active'
    assert db.scalars(select(ProductNameChange)).all() == []


@pytest.mark.anyio
async def test_source_name_change_never_creates_pending(catalog):
    db, session = catalog
    await sync.apply_records(session, [record(name='商品1')])
    await session.commit()
    sku = db.scalars(select(Sku)).one()
    mark_manual_override(sku, 'name', user_id=9)
    await sync.apply_records(session, [record(name='来源A')])
    await session.commit()
    assert sku.name == '来源A'
    await sync.apply_records(session, [record(name='来源B')])
    await session.commit()
    assert sku.name == '来源B'
    assert db.scalars(select(ProductNameChange)).all() == []


@pytest.mark.anyio
async def test_auto_override_groups_notification_by_product(catalog, monkeypatch):
    from app.modules.notification import service as notification_service

    db, session = catalog
    calls: list[dict] = []

    async def capture(session_, **kwargs):
        calls.append(kwargs)
        return 1

    monkeypatch.setattr(notification_service, 'notify_approvers', capture)
    await sync.apply_records(session, [record(cost_price='100', sale_price='200')])
    await session.commit()
    assert calls == []  # 首次只建基线，不发“已更新”

    await sync.apply_records(session, [
        record(name='新名称', pic='https://example.org/new.png', cost_price='110'),
    ])
    await session.commit()
    assert len(calls) == 1
    call = calls[0]
    assert call['type_'] == 'product_jst_auto_update'
    assert call['business_type'] == 'product_jst_auto_update'
    assert 'SKU 名称' in call['content']
    assert 'SKU 图片' in call['content']
    assert '手工修改' not in call['content']
    # 2026-12-12 口径对齐：cost_price 的显示名从「出厂价」更正为「成本价」。
    assert '成本价' in call['content']


@pytest.mark.anyio
@pytest.mark.parametrize('case', ['missing','inactive','changed','failure','empty','dry'])
async def test_catalog_reconciliation(catalog, case):
    from app.modules.product.jst_reconcile import reconcile_catalog
    from app.modules.product.service import require_available_sku
    from app.core.errors import AppError
    db, session = catalog
    await sync.apply_records(session, [record(1), record(2)])
    await session.commit()
    sku = db.scalar(select(Sku).where(Sku.sku_code == 'SKU-2'))

    @asynccontextmanager
    async def sessions():
        yield session

    async def reader(codes):
        if case == 'empty':
            return []
        if case == 'failure' and len(codes) == 1:
            raise ValueError('timeout')
        rows = [record(1)] if 'SKU-1' in codes else []
        if case == 'inactive':
            rows.append(record(2, enabled=-1))
        if case == 'changed' and len(codes) == 1:
            rows.append(record(2))
        return rows

    if case in ('failure','empty'):
        with pytest.raises(ValueError):
            await reconcile_catalog(sessions=sessions, reader=reader)
    else:
        await reconcile_catalog(sessions=sessions, reader=reader, dry_run=case == 'dry')
    if case in ('missing','inactive'):
        from app.modules.product.service import build_product_stmt, build_sku_overview_stmt
        assert sku.status == ('jst_missing' if case == 'missing' else 'disabled')
        assert sku.deleted_at is None
        shown = list(db.scalars(build_sku_overview_stmt(status='all')))
        assert (sku in shown) == (case == 'inactive')
        assert db.scalar(build_product_stmt()) is not None  # one other visible variant
        assert sku.jst_enabled == (-1 if case == 'inactive' else 1)
        with pytest.raises(AppError):
            await require_available_sku(session, sku.id)
        await sync.apply_records(session, [record(2)])
    assert sku.status == 'active'


def test_catalog_lookup_rejects_partial():
    from app.modules.product.jst_catalog_read import checked_catalog
    data = dict(page_index=1, page_count=0, data_count=0, datas=[], has_next=False, issuccess=True, code=0)
    assert checked_catalog(data) == []
    for change in [dict(has_next=True), dict(data_count=2), dict(issuccess=False), dict(code=1)]:
        with pytest.raises(ValueError):
            checked_catalog({**data, **change})


@pytest.mark.anyio
async def test_reconcile_bundles_separately(catalog):
    from app.modules.product.jst_reconcile import reconcile_catalog
    db, session = catalog
    await sync.apply_records(session, [record(1), record(2), record(3)])
    for sku in db.scalars(select(Sku).where(Sku.sku_code != 'SKU-3')):
        sku.jst_id, sku.jst_bundle_code = None, sku.sku_code
    await session.commit()

    @asynccontextmanager
    async def sessions():
        yield session

    async def reader(codes):
        assert 'SKU-3' not in codes
        return [record(1, autoid='SKU-1')] if 'SKU-1' in codes else []

    result = await reconcile_catalog(sessions=sessions, reader=reader, kind='bundle')
    assert result['disabled'] == ['SKU-2']
    assert (await reconcile_catalog(sessions=sessions, reader=reader, kind='bundle'))['disabled'] == []


@pytest.mark.anyio
async def test_removed_last_variant_reappears_on_sync(catalog):
    from app.modules.product.service import build_product_stmt, build_sku_overview_stmt
    from app.modules.product.jst_reconcile import reconcile_catalog
    db, session = catalog
    await sync.apply_records(session, [record(1), record(2, i_id='OTHER', enabled=-1)])
    await session.commit()
    original = db.scalar(select(Sku).where(Sku.sku_code == 'SKU-2'))
    original_id = original.id

    @asynccontextmanager
    async def sessions():
        yield session

    async def reader(codes):
        return [record(1)] if 'SKU-1' in codes else []

    await reconcile_catalog(sessions=sessions, reader=reader)
    assert db.scalar(build_product_stmt().where(Product.id == original.product_id)) is None
    assert db.scalar(build_sku_overview_stmt(keyword='SKU-2', status='all')) is None
    assert db.get(Sku, original_id).status == 'jst_missing'
    await sync.apply_records(session, [record(2, i_id='OTHER')])
    await session.commit()
    assert db.scalar(build_product_stmt().where(Product.id == original.product_id))
    assert db.scalar(build_sku_overview_stmt(keyword='SKU-2')).id == original_id


@pytest.mark.anyio
async def test_old_code_removal_never_deletes_skus(catalog):
    import httpx
    from fastapi import FastAPI
    from app.core.database import get_db
    from app.core.deps import get_current_user
    from app.core.errors import register_exception_handlers
    from app.modules.product.router import router

    db, session = catalog
    records = [record(1), record(2), record(3)]
    await sync.apply_records(session, records)
    await session.commit()
    rows = db.scalars(select(Sku).order_by(Sku.id)).all()
    codes = {str(row.id): row.sku_code for row in rows[:2]}
    app = FastAPI()
    app.include_router(router)
    register_exception_handlers(app)
    app.dependency_overrides[get_db] = lambda: session
    perms = set()
    app.dependency_overrides[get_current_user] = lambda: make_user(101, permissions=perms)
    url = '/skus/batch-delete'
    body = dict(confirmed=True, codes=codes)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
        assert (await client.post(url, json=body)).status_code == 403
        perms.add('product:view')
        assert (await client.post(url, json={'codes': codes})).status_code == 400
        for selection in (codes, {str(rows[0].id): rows[0].sku_code}):
            response = await client.post(url, json=dict(confirmed=True, codes=selection))
            assert response.status_code == 410, response.text
    db.expire_all()
    assert all(row.deleted_at is None for row in rows)
    assert not db.scalars(select(AuditLog).where(AuditLog.action == 'delete')).all()


@pytest.mark.anyio
async def test_clear_code_preserves_sku_and_sync_and_cannot_restore(catalog):
    import httpx
    from fastapi import FastAPI
    from app.core.database import get_db
    from app.core.deps import get_current_user
    from app.core.errors import register_exception_handlers
    from app.modules.product.router import router

    db, session = catalog
    records = [record(i, cost_price=20) for i in (1, 2)]
    await sync.apply_records(session, records)
    await session.commit()
    rows = db.scalars(select(Sku).order_by(Sku.id)).all()
    first = rows[0]
    mark_manual_override(first, 'weight', user_id=1)
    db.commit()
    codes = {str(row.id): row.sku_code for row in rows}
    app = FastAPI()
    app.include_router(router)
    register_exception_handlers(app)
    app.dependency_overrides[get_db] = lambda: session
    perms = set()
    app.dependency_overrides[get_current_user] = lambda: make_user(101, permissions=perms)
    url = '/skus/change-codes'
    body = dict(confirmed=True, codes=codes, operation='clear')
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
        assert (await client.post(url, json=body)).status_code == 403
        perms.add('product:view')
        assert (await client.post(url, json={**body, 'confirmed':False})).status_code == 400
        stale = {**codes, str(first.id): 'changed'}
        assert (await client.post(url, json={**body, 'codes':stale})).status_code == 409
        assert all(r.crm_code == r.sku_code for r in rows)
        result = await client.post(url, json=body)
        assert result.status_code == 200, result.text
        assert (await client.post(url, json=body)).status_code == 409
        await sync.apply_records(session, records)
        await session.commit()
        db.expire_all()
        for r in rows:
            assert serialize_sku(r)['crm_code'] is None and r.deleted_at is None
            assert r.name and r.source_image_url and r.sku_code == codes[str(r.id)]
            assert db.scalar(select(ProductCost.factory_cost).where(ProductCost.sku_id == r.id)) == 20
        restore = dict(confirmed=True, operation='restore', codes={str(first.id):first.sku_code})
        assert (await client.post(url, json=restore)).status_code == 400
        assert has_manual_override(first, 'weight')
        logs = db.scalars(select(AuditLog).where(AuditLog.action == 'clear_sku_code')).all()
        assert len(logs) == 2 and all(log.operator_id == 101 for log in logs)
        for log in logs:
            assert log.before_data['sku_code'] == codes[str(log.business_id)]
            assert log.after_data['sku_code'] is None
        await sync.apply_records(session, [record(2, sku_id="CORRECTED")])
        await session.commit()
        db.expire_all()
        assert rows[1].sku_code == "CORRECTED"
        assert all(row.crm_code is None and row.deleted_at is None for row in rows)


@pytest.mark.anyio
async def test_cleared_code_not_selectable_for_new_business(catalog):
    from app.core.errors import AppError
    from app.modules.pricing.router import products_for_pricing
    from app.modules.product.service import require_available_sku
    from app.modules.sample.router import _add_item

    db, session = catalog
    await sync.apply_records(session, [record(1), record(2)])
    await session.commit()
    old, live = db.scalars(select(Sku).order_by(Sku.id)).all()
    old.manual_fields = {"crm_code": None}
    db.commit()
    actor = make_user(101, permissions={"product:view"})
    choices = (await products_for_pricing(actor, session))["data"]
    assert [item["id"] for item in choices] == [live.id]
    assert (await require_available_sku(session, live.id)).sku_code == "SKU-2"
    with pytest.raises(AppError, match="编码未维护"):
        await require_available_sku(session, old.id)
    with pytest.raises(AppError, match="编码未维护"):
        await _add_item(session, actor, 1, old.id, 1, None)
    assert old.sku_code == "SKU-1" and old.deleted_at is None
