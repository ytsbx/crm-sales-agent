from contextlib import asynccontextmanager
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import func, select

from app.core.database import get_db
from app.core.deps import get_current_user
from app.core.errors import AppError, register_exception_handlers
from app.core.jsonio import DecimalJSONResponse
from app.modules.product.model import Product, Sku, SkuBundleComponent
from app.modules.product.bundles import normalize_components, list_related_bundles, list_bundles
from app.modules.product.jst_catalog_read import parse_page
from app.modules.product.field_overrides import mark_manual_override
from app.modules.product import jst_sync as sync
from app.modules.integration.model import ExternalSyncWatermark
from app.modules.pricing import service as pricing
from app.modules.pricing.model import PriceRule
from conftest import make_user
from test_jst_product_sync import catalog, record


@pytest.fixture
def bundles(catalog):
    db, session = catalog
    SkuBundleComponent.__table__.create(db.get_bind(), checkfirst=True)
    return db, session


def bundle(code='PACK-1', **values):
    return {'sku_id':code, 'i_id':'KITS', 'name':'成品+半成品套装', 'enabled':1,
            'pic':'https://example.org/kit.png',
            'items':[{'src_sku_id':'SKU-1','qty':'2'}, {'src_sku_id':'UNKNOWN','qty':'0.125'}], **values}


@pytest.mark.parametrize('items', [None, [], [{'src_sku_id':'x','qty':0}], [{'src_sku_id':'x','qty':True}],
    [{'src_sku_id':'x','qty':'-1'}], [{'src_sku_id':'x','qty':'NaN'}], [{'src_sku_id':'x','qty':'1.0001'}],
    [{'src_sku_id':'PACK-1','qty':1}], [{'src_sku_id':' ','qty':1}],
    [{'src_sku_id':'x','qty':1},{'src_sku_id':'x','qty':2}]])
def test_invalid_components_reject_page(items):
    with pytest.raises(ValueError): normalize_components(bundle(items=items))


def test_reader_keeps_bundle_prices_and_weight_but_only_component_identity_and_quantity():
    raw = bundle(cost_price='666', sale_price='999', weight=50,
                 items=[{'src_sku_id':'x','qty':10, 'sale_price':100}])
    result = parse_page({'page_index':1,'has_next':False,'datas':[raw]},1,kind='bundle')
    output = result['records'][0]
    assert output['items'] == [{'src_sku_id':'x','qty':10}]
    assert output['weight'] == 50
    # 聚水潭两个价格现在要导入，组合商品也一样
    assert output['cost_price'] == '666' and output['sale_price'] == '999'


@pytest.mark.anyio
async def test_bundle_with_unmatched_component_does_not_supply_automatic_price(bundles):
    db, session = bundles
    PriceRule.__table__.create(db.get_bind(), checkfirst=True)
    await sync.apply_records(session, [record()])
    await sync.apply_records(session, [
        bundle(cost_price='8', sale_price='12'),
        bundle('PACK-2', cost_price='8', sale_price='12', items=[{'src_sku_id': 'SKU-1', 'qty': 1}]),
    ], kind='bundle')
    await session.commit()
    incomplete, complete = db.scalars(select(Sku).where(Sku.jst_bundle_code.is_not(None)).order_by(Sku.id)).all()
    customer = SimpleNamespace(id=1, level=None)
    lookup = dict(customer=customer, quantity=Decimal(1), include_customer_specific=False)
    result = await pricing.lookup_applicable_price(session, sku_id=incomplete.id, **lookup)
    assert result['status'] == 'pending' and result['unit_price'] is None
    assert 'UNKNOWN' in result['fallback_note']
    quote_price = await pricing.lookup_applicable_price(session, sku_id=complete.id, **lookup)
    assert Decimal(quote_price['unit_price_exact']) == Decimal('12')
    with pytest.raises(AppError, match='人工核价') as error:
        await pricing.calculate_price(session, sku_id=incomplete.id, quantity=Decimal(1))
    assert error.value.http_status == 409


@pytest.mark.anyio
async def test_bundle_replay_manual_data_and_composition_change(bundles):
    db, session = bundles
    await sync.apply_records(session,[record()]);await session.commit()
    assert (await sync.apply_records(session,[bundle(cost_price=999,weight=88)],kind='bundle'))['created'] == 1
    await session.commit()
    sku=db.scalars(select(Sku).where(Sku.jst_bundle_code=='PACK-1')).one()
    assert sku.unit=='' and sku.weight==Decimal('88') and sku.carton_extra_labor_cost is None
    assert (await sync.apply_records(session,[bundle(cost_price=999,weight=89)],kind='bundle'))['updated'] == 1
    assert sku.weight == Decimal('89')
    sku.weight=Decimal('1.234');sku.unit_package_volume=Decimal('0.0123');sku.carton_extra_labor_cost=Decimal('7.89')
    mark_manual_override(sku, 'weight', user_id=1)
    await session.commit()
    result=await sync.apply_records(session,[bundle(cost_price=888,weight=99)],kind='bundle');await session.commit()
    # 组成没变、手工字段没被覆盖，但聚水潭成本从 999 变 888 要计一次价格更新
    assert result == {'created':0,'updated':2,'skipped':0}
    assert db.scalar(select(func.count()).select_from(SkuBundleComponent))==2
    assert sku.weight==Decimal('1.234') and sku.unit_package_volume==Decimal('0.0123') and sku.carton_extra_labor_cost==Decimal('7.89')
    changed=bundle(items=[{'src_sku_id':'SKU-1','qty':'10'}])
    assert (await sync.apply_records(session,[changed],kind='bundle'))['updated']==1
    await session.commit()
    component=db.scalars(select(SkuBundleComponent)).one()
    assert component.quantity==Decimal('10.000')
    # 未知组成只保留编码，不自动生成假SKU。
    assert db.scalar(select(func.count()).select_from(Sku))==2


@pytest.mark.anyio
async def test_related_bundles_alias_pagination_and_unavailable_components(bundles):
    db,session=bundles
    await sync.apply_records(session,[record()]);await session.commit()
    component=db.scalars(select(Sku)).one();pid=component.product_id
    await sync.apply_records(session,[bundle(),bundle('PACK-2')],kind='bundle');await session.commit()
    await sync.apply_records(session,[record(sku_id='RENAMED')]);await session.commit()
    page=await list_related_bundles(session,pid,1,1)
    assert page['total']==2 and len(page['items'])==1
    row=page['items'][0];known=next(c for c in row['components'] if c['code']=='SKU-1')
    assert known['sku_id']==component.id and known['product_id']==pid
    assert 'carton_extra_labor_cost' not in row
    unknown=next(c for c in row['components'] if c['code']=='UNKNOWN')
    assert unknown['sku_id'] is None and unknown['name'] is None
    second=await list_related_bundles(session,pid,2,1)
    assert second['items'][0]['id']!=row['id']
    kit_product=db.get(Product,row['product_id'])
    assert (await list_related_bundles(session,kit_product.id,1,20))['total']==2
    # 软删组成后，套装仍可看见，但不得指向已删资料。
    component.deleted_at=datetime.now(UTC);await session.commit()
    own=await list_related_bundles(session,kit_product.id,1,20)
    assert own['items'][0]['components'][0]['sku_id'] is None
    kit_product.deleted_at=datetime.now(UTC);await session.commit()
    assert (await list_related_bundles(session,pid,1,20))['total']==0


@pytest.mark.anyio
async def test_bad_page_rolls_back_components_and_does_not_restore_deleted(bundles):
    db,session=bundles
    await sync.apply_records(session,[bundle()],kind='bundle');await session.commit()
    try:
        await sync.apply_records(session,[bundle(items=[{'src_sku_id':'x','qty':3}]),bundle('BAD',items=[])],kind='bundle')
    except ValueError:
        await session.rollback()
    assert {c.component_code for c in db.scalars(select(SkuBundleComponent))}=={'SKU-1','UNKNOWN'}
    kit=db.scalars(select(Sku)).one();kit.deleted_at=datetime.now(UTC);await session.commit()
    assert (await sync.apply_records(session,[bundle()],kind='bundle'))['skipped']==1
    assert kit.deleted_at is not None


@pytest.mark.anyio
async def test_bundle_api_permissions_and_source_guard(bundles):
    from app.modules.product.router import router
    db,session=bundles
    await sync.apply_records(session,[bundle(cost_price='9.45', sale_price='11.50')],kind='bundle');await session.commit()
    sku=db.scalars(select(Sku)).one()
    app=FastAPI(default_response_class=DecimalJSONResponse);app.include_router(router);register_exception_handlers(app)
    app.dependency_overrides[get_db]=lambda:session
    def permissions(*values):
        app.dependency_overrides[get_current_user]=lambda:make_user(101,roles=('salesperson',),permissions=values)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://test') as client:
        permissions()
        assert (await client.get(f'/products/{sku.product_id}/bundles')).status_code==403
        permissions('product:view','product:manage')
        result=await client.get(f'/products/{sku.product_id}/bundles?page=1&page_size=1')
        assert result.status_code==200 and result.json()['data']['total']==1
        row = result.json()['data']['items'][0]
        assert row['factory_cost'] is None and Decimal(str(row['sale_price'])) == Decimal('11.50')
        permissions('product:view','product:manage','price:manage')
        focused=await client.get(f'/products/{sku.product_id}/bundles?bundle_id={sku.id}')
        assert Decimal(str(focused.json()['data']['items'][0]['factory_cost'])) == Decimal('9.45')
        unrelated=await client.get(f'/products/{sku.product_id}/bundles?bundle_id={sku.id+1}')
        assert unrelated.json()['data']['items'] == []
        assert (await client.patch(f'/skus/{sku.id}',json={'sku_code':'x'})).status_code==409
        assert (await client.patch(f'/skus/{sku.id}',json={'name':'x'})).status_code==409
        assert (await client.patch(f'/skus/{sku.id}',json={'weight':'3.45'})).status_code==409
        assert (await client.post(f'/skus/{sku.id}/disable')).status_code==409
        assert (await client.post(f'/skus/{sku.id}/enable')).status_code==409


@pytest.mark.anyio
async def test_global_bundle_list_and_product_tab_exclusion(bundles):
    db, session = bundles
    normal = Product(name='普通产品', jst_style_code='NORMAL')
    kit_product = Product(name='款式 KIT', jst_style_code='KIT')
    empty = Product(name='空产品', jst_style_code='EMPTY')
    mixed = Product(name='混合产品', jst_style_code='MIXED')
    for value in (normal, kit_product, empty, mixed):
        session.add(value)
    await session.flush()

    component = Sku(product_id=normal.id, sku_code='COMP-1', name='组成商品', unit='件')
    kit = Sku(product_id=kit_product.id, sku_code='KIT-1', jst_bundle_code='KIT-1',
              name='套装一', unit='', status='active')
    mixed_normal = Sku(product_id=mixed.id, sku_code='MIX-1', jst_id='MIX-1', name='混合普通', unit='件')
    mixed_kit = Sku(product_id=mixed.id, sku_code='KIT-2', jst_bundle_code='KIT-2',
                    name='套装二', unit='', status='disabled')
    for value in (component, kit, mixed_normal, mixed_kit):
        session.add(value)
    await session.flush()
    for value in (
        SkuBundleComponent(bundle_sku_id=kit.id, component_code='COMP-1', quantity=Decimal('2')),
        SkuBundleComponent(bundle_sku_id=mixed_kit.id, component_code='COMP-1', quantity=Decimal('3')),
    ):
        session.add(value)
    await session.commit()

    page = await list_bundles(session, page=1, page_size=20)
    assert page['total'] == 2
    assert {row['sku_code'] for row in page['items']} == {'KIT-1', 'KIT-2'}
    first = next(row for row in page['items'] if row['sku_code'] == 'KIT-1')
    # 父产品名是“款式 KIT”占位时，列表显示从套装名推导出的可读名。
    assert first['product_name'] == '套装一'
    assert first['component_count'] == 1
    assert first['components'][0]['product_id'] == normal.id
    assert (await list_bundles(session, keyword='COMP-1', page=1, page_size=20))['total'] == 2
    disabled = await list_bundles(session, status='disabled', page=1, page_size=20)
    assert disabled['total'] == 1 and disabled['items'][0]['sku_code'] == 'KIT-2'

    from app.modules.product.router import router
    app = FastAPI(default_response_class=DecimalJSONResponse)
    app.include_router(router)
    register_exception_handlers(app)
    app.dependency_overrides[get_db] = lambda: session
    def permissions(*values):
        app.dependency_overrides[get_current_user] = lambda: make_user(
            101, roles=('salesperson',), permissions=values)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
        permissions()
        assert (await client.get('/product-bundles')).status_code == 403
        assert (await client.get(f'/product-bundles/{kit.id}')).status_code == 403
        permissions('product:view')
        result = (await client.get('/product-bundles?keyword=COMP-1&page=1&page_size=20')).json()['data']
        assert result['total'] == 2
        detail = (await client.get(f'/product-bundles/{kit.id}')).json()['data']
        assert detail['sku_code'] == 'KIT-1'
        assert detail['product_name'] == '套装一'
        assert detail['component_count'] == 1
        assert detail['components'][0]['product_id'] == normal.id
        # 普通 SKU 不能被当成套装详情打开
        assert (await client.get(f'/product-bundles/{component.id}')).status_code == 404
        assert (await client.get('/product-bundles/999999')).status_code == 404
        # 产品页签排除“只有套装 SKU”的承载产品；普通、空资料、混合产品仍保留。
        default_names = {
            row['name'] for row in (await client.get('/products?page=1&page_size=20')).json()['data']['items']
        }
        assert default_names == {'普通产品', '款式 KIT', '空产品', '混合产品'}
        filtered_names = {
            row['name'] for row in (await client.get('/products?exclude_bundles=true&page=1&page_size=20')).json()['data']['items']
        }
        assert filtered_names == {'普通产品', '空产品', '混合产品'}


@pytest.mark.anyio
async def test_bundle_sync_uses_separate_checkpoint(bundles,monkeypatch):
    db,session=bundles
    @asynccontextmanager
    async def sessions():
        try:
            yield session
            await session.commit()
        except BaseException:
            await session.rollback()
            raise
    async def reader(begin,end,page):
        assert not db.in_transaction()
        return {'page':page,'has_next':False,'records':[bundle()]}
    monkeypatch.setattr(sync.settings,'jst_product_initial_since','2026-12-01 00:00:00')
    result=await sync.run_sync(sessions=sessions,reader=reader,kind='bundle',now=datetime(2026,12,5,tzinfo=UTC),max_pages=1,image_checker=None)
    assert result['created']==1
    cursor=db.scalars(select(ExternalSyncWatermark)).one()
    assert cursor.object_type=='product_bundle_all_states' and cursor.status=='idle'


@pytest.mark.anyio
async def test_bundle_parent_prefers_exact_style_product_over_component(bundles):
    db, session = bundles
    await sync.apply_records(session, [record()])
    await session.commit()
    component = db.scalars(select(Sku)).one()

    # 聚水潭 i_id 是套装自己的款号；CRM 已有同款号产品时，必须挂它，
    # 不能因为组件里有 SKU-1 就挂到组件产品下面。
    placeholder = Product(name='款式 KITS', jst_style_code='KITS')
    session.add(placeholder)
    await session.commit()

    await sync.apply_records(session, [bundle()], kind='bundle')
    await session.commit()

    kit = db.scalars(select(Sku).where(Sku.jst_bundle_code == 'PACK-1')).one()
    assert kit.product_id == placeholder.id
    assert placeholder.deleted_at is None
    assert kit.product_id != component.product_id


@pytest.mark.anyio
async def test_bundle_parent_falls_back_to_exact_sku_product(bundles):
    db, session = bundles
    await sync.apply_records(session, [record()])
    await session.commit()
    component = db.scalars(select(Sku)).one()

    # i_id 不是款号、而是主商品 SKU 编码时，按 SKU 精确找产品仍然允许。
    session.add(Sku(product_id=component.product_id, sku_code='KITS', name='主商品', unit=''))
    await session.commit()

    await sync.apply_records(session, [bundle()], kind='bundle')
    await session.commit()

    kit = db.scalars(select(Sku).where(Sku.jst_bundle_code == 'PACK-1')).one()
    assert kit.product_id == component.product_id


@pytest.mark.anyio
async def test_bundle_parent_keeps_existing_and_never_guesses_from_components(bundles):
    db, session = bundles
    await sync.apply_records(session, [record()])
    await session.commit()
    component = db.scalars(select(Sku)).one()

    current = Product(name='现有组合装产品', jst_style_code='CURRENT')
    session.add(current)
    await session.flush()
    existing = Sku(
        product_id=current.id, sku_code='PACK-1', jst_bundle_code='PACK-1',
        name='旧套装', unit='',
    )
    session.add(existing)
    await session.commit()

    # i_id 找不到任何精确目标：存量套装保持原归属，不拿组件重新猜。
    await sync.apply_records(session, [bundle(i_id='UNKNOWN-STYLE')], kind='bundle')
    await session.commit()
    assert existing.product_id == current.id

    # 新套装没有精确目标：建 i_id 款号的占位产品，也不挂到组件产品。
    await sync.apply_records(session, [bundle('PACK-NEW', i_id='UNKNOWN-STYLE')], kind='bundle')
    await session.commit()
    new_kit = db.scalars(select(Sku).where(Sku.jst_bundle_code == 'PACK-NEW')).one()
    new_product = db.get(Product, new_kit.product_id)
    assert new_product.name == '款式 UNKNOWN-STYLE'
    assert new_product.id not in (component.product_id, current.id)


@pytest.mark.anyio
async def test_repair_bundle_ownership_dry_run_and_apply(bundles):
    from scripts.repair_bundle_product_ownership import apply_plan, build_plan

    db, session = bundles
    source = Product(name='错误挂靠产品', jst_style_code='SOURCE')
    target = Product(name='款式 KITS', jst_style_code='KITS')
    session.add(source)
    session.add(target)
    await session.flush()
    sku = Sku(
        product_id=source.id, sku_code='PACK-1', jst_bundle_code='PACK-1',
        name='成品+半成品套装', unit='',
    )
    session.add(sku)
    await session.commit()

    plan = await build_plan(session, {'PACK-1': 'KITS'})
    assert len(plan) == 1
    # 只预览不写库
    assert sku.product_id == source.id

    await apply_plan(session, plan)
    assert sku.product_id == target.id
    assert await build_plan(session, {'PACK-1': 'KITS'}) == []

    with pytest.raises(ValueError, match='目标款号没有有效产品'):
        await build_plan(session, {'PACK-1': 'MISSING'})
