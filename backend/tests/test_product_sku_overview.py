# coding: utf-8
"""产品中心首页 SKU 平铺接口：搜索、筛选、价格与组合装标识。"""
from datetime import date
from decimal import Decimal

import httpx
import pytest
from fastapi import FastAPI

from app.core.database import get_db
from app.core.deps import get_current_user
from app.core.jsonio import DecimalJSONResponse
from app.modules.pricing.model import PriceRule, ProductCost
from app.modules.agent import runtime, tools
from app.modules.agent.model import AgentSession
from app.modules.product.model import Product, Sku, SkuWarehouseStock
from app.modules.product.router import router
from conftest import make_user
from test_jst_product_sync import catalog


@pytest.mark.anyio
async def test_agent_sku_context_uses_exact_sku_and_price_permissions(catalog):
    db, session = catalog
    PriceRule.__table__.create(db.get_bind(), checkfirst=True)
    product = Product(name='充气泵')
    session.add(product)
    await session.flush()
    first = Sku(product_id=product.id, sku_code='0010101', name='脚泵')
    second = Sku(product_id=product.id, sku_code='0010102', name='手泵')
    session.add(first)
    session.add(second)
    await session.flush()
    for sku, factory, sale in ((first, '1.50', '3.50'), (second, '8', '12')):
        session.add(ProductCost(sku_id=sku.id, factory_cost=Decimal(factory), sale_price=Decimal(sale),
                                cost_complete=True, currency='CNY', effective_from=date.today()))
    await session.commit()

    prompt = runtime.render_context(AgentSession(context_type='sku', context_id=first.id))
    assert f'sku_id={first.id}' in prompt and 'get_sku' in prompt
    reader = make_user(1, permissions={'product:view'})
    manager = make_user(2, permissions={'product:view', 'price:manage'})
    offered = tools.openai_tools(reader, query='这个产品的成本和价格规则是什么？')
    assert 'get_sku' in {item['function']['name'] for item in offered}
    result = await tools.get_sku(tools.ToolContext(session, reader, 1), first.id)
    assert result['sku_code'] == '0010101' and result['basic_sale_price'] == Decimal('3.50')
    assert 'factory_cost' not in result and 'control_price' not in result
    result = await tools.get_sku(tools.ToolContext(session, manager, 1), first.id)
    assert result['factory_cost'] == Decimal('1.50') and result['control_price']['state'] == 'missing'


def _client(session):
    app = FastAPI(default_response_class=DecimalJSONResponse)
    app.include_router(router)
    app.dependency_overrides[get_db] = lambda: session
    app.dependency_overrides[get_current_user] = lambda: make_user(
        1, roles=('admin',), permissions={'product:view'},
    )
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test')


@pytest.mark.anyio
async def test_sku_overview_searches_filters_and_exposes_three_prices(catalog):
    from app.modules.product.model import SkuBundleComponent
    db, session = catalog
    SkuBundleComponent.__table__.create(db.get_bind(), checkfirst=True)
    SkuWarehouseStock.__table__.create(db.get_bind(), checkfirst=True)
    bath = Product(name='七巧浴桶【方形】', jst_style_code='3343ZYSG',
                   product_category_code='bath', style_category_code='bucket')
    chair = Product(name='灰白坐姿椅', jst_style_code='CHAIR-1',
                    product_category_code='chair')
    session.add(bath)
    session.add(chair)
    await session.flush()
    single = Sku(product_id=bath.id, sku_code='3343ZYSG-65', name='七巧浴桶 65*65',
                 specification='65*65*60cm', unit='个', weight=Decimal('2.5'),
                 carton_qty=4, status='active')
    bundle = Sku(product_id=bath.id, sku_code='BNL3343', name='七巧浴桶套装',
                 jst_bundle_code='BNL3343', unit='个', status='active')
    other = Sku(product_id=chair.id, sku_code='CHAIR-01', name='灰白坐姿椅',
                unit='个', status='active')
    session.add(single)
    session.add(bundle)
    session.add(other)
    await session.flush()
    for sku, factory, sale in ((single, '12.5', '99'), (bundle, '20', '150')):
        session.add(ProductCost(
            sku_id=sku.id, factory_cost=Decimal(factory), sale_price=Decimal(sale),
            cost_complete=True, currency='CNY', effective_from=date.today(),
        ))
    await session.commit()

    async with _client(session) as client:
        page = (await client.get('/skus/overview', params={'keyword': '七巧65'})).json()['data']
        assert page['total'] == 1
        row = page['items'][0]
        assert row['sku_code'] == '3343ZYSG-65'
        assert row['sku_type'] == 'single'
        assert float(row['factory_cost']) == 12.5
        assert float(row['sale_price']) == 99

        all_rows = (await client.get('/skus/overview')).json()['data']
        assert all_rows['total'] == 3
        missing = (await client.get('/skus/overview', params={'issue': 'sale_price'})).json()['data']
        assert missing['total'] == 1 and missing['items'][0]['sku_code'] == 'CHAIR-01'
        assert 'sale_price' in missing['items'][0]['issues']
        from io import BytesIO
        from openpyxl import load_workbook
        exported = await client.get('/skus/overview', params={'issue': 'sale_price', 'export_xlsx': True})
        sheet = load_workbook(BytesIO(exported.content)).active
        assert sheet.max_row == 2 and sheet['A2'].value == 'CHAIR-01'
        assert '缺基本售价' in sheet['D2'].value and sheet['E2'].value is None
        assert [row['sku_code'] for row in all_rows['items']][0] == '3343ZYSG-65'

        bundles = (await client.get('/skus/overview', params={'sku_type': 'bundle'})).json()['data']
        assert bundles['total'] == 1 and bundles['items'][0]['sku_code'] == 'BNL3343'

        category = (await client.get('/skus/overview', params={'product_category': 'chair'})).json()['data']
        assert category['total'] == 1 and category['items'][0]['sku_code'] == 'CHAIR-01'

        filters = {"product_category": "bath,chair", "style_category": "bucket,__uncategorized__",
                   "issue": "cost,stock"}
        matched = (await client.get('/skus/overview', params=filters)).json()['data']
        assert matched['total'] == 1 and matched['items'][0]['sku_code'] == 'CHAIR-01'
        from io import BytesIO
        from openpyxl import load_workbook
        exported = await client.get('/skus/overview', params={**filters, "export_xlsx": True})
        book = load_workbook(BytesIO(exported.content))
        assert book.active.max_row == 2 and book.active['A2'].value == 'CHAIR-01'
        filters["issue"] = "box,cost"
        assert (await client.get('/skus/overview', params=filters)).json()['data']['total'] == 3
        filters["style_category"] = "bucket,other"
        assert (await client.get('/skus/overview', params=filters)).json()['data']['total'] == 2

        # 没有 price:manage 也能看到三个基础价格（2026-12-08 口径）。
        assert row['price_visible'] is True


@pytest.mark.anyio
async def test_sku_overview_preserves_source_status_and_filters_each_disabled_state(catalog):
    db, session = catalog
    SkuWarehouseStock.__table__.create(db.get_bind(), checkfirst=True)
    product = Product(name='测试商品')
    session.add(product)
    await session.flush()
    states = {
        'SOURCE-ENABLED': (1, 'active'),
        'SOURCE-STANDBY': (0, 'disabled'),
        'SOURCE-DISABLED': (-1, 'disabled'),
        'LOCAL-DISABLED': (None, 'disabled'),
    }
    for code, (enabled, status) in states.items():
        session.add(Sku(product_id=product.id, sku_code=code, jst_enabled=enabled, status=status))
    await session.commit()

    async with _client(session) as client:
        page = (await client.get('/skus/overview', params={'status': 'all'})).json()['data']
        assert {row['sku_code']: row['jst_enabled'] for row in page['items']} == {
            code: enabled for code, (enabled, _) in states.items()
        }

        for status, code in {
            'active': 'SOURCE-ENABLED',
            'standby': 'SOURCE-STANDBY',
            'jst_disabled': 'SOURCE-DISABLED',
            'local_disabled': 'LOCAL-DISABLED',
        }.items():
            page = (await client.get('/skus/overview', params={'status': status})).json()['data']
            assert page['total'] == 1
            assert page['items'][0]['sku_code'] == code

        page = (await client.get('/skus/overview', params={'status': 'disabled'})).json()['data']
        assert page['total'] == 3


@pytest.mark.anyio
async def test_packaging_filtered_export_and_import(catalog):
    from io import BytesIO
    from openpyxl import load_workbook
    from app.modules.product.sku_sheet import issues, parse_sheet

    db, session = catalog
    SkuWarehouseStock.__table__.create(db.get_bind(), checkfirst=True)
    product = Product(name='产品')
    session.add(product)
    await session.flush()
    sku = Sku(product_id=product.id, sku_code='00101', jst_id='JST-00101', name='=123', specification='原规格', carton_length=Decimal('125'))
    session.add(sku)
    await session.commit()
    async with _client(session) as client:
        response = await client.get('/skus/overview', params={'issue':'cost','export_xlsx':True})
    book = load_workbook(BytesIO(response.content))
    sheet = book.active
    assert sheet['A2'].value == '00101' and sheet['B2'].data_type == 's'
    assert sheet['K2'].value == 12.5
    assert sheet['D2'].value == '缺产品图、缺基本售价、缺成本价、缺箱规、缺内箱、缺外箱、缺装箱数、缺净重、缺毛重'
    assert 'sale_price' not in issues({'warehouses': {}, 'sale_price': 0})
    assert 'sale_price' in issues({'warehouses': {}, 'factory_cost': 12})
    assert 'stock' in issues({'warehouses':{'a':{'qty':0}}})
    sheet['K2'] = None
    sheet['L2'] = 10.5
    sheet['N2'] = 5
    out = BytesIO()
    book.save(out)
    assert 'carton_length' not in parse_sheet(out.getvalue())['00101'][1]
    app = FastAPI(default_response_class=DecimalJSONResponse)
    app.include_router(router)
    app.dependency_overrides[get_db] = lambda: session
    app.dependency_overrides[get_current_user] = lambda: make_user(1, permissions={'product:view'})
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
        files = {'file':('sku.xlsx',out.getvalue())}
        url = '/skus/packaging/import'
        preview = await client.post(url,files=files)
        assert preview.json()['data']['changed'] == 1 and sku.carton_width is None
        saved = await client.post(url+'?apply=true',files=files)
        assert saved.status_code == 200
        assert sku.carton_width == 105 and sku.carton_length == 125 and sku.carton_qty == 5

        assert preview.json()['data']['filled'] == 2
        assert preview.json()['data']['cleared'] == 0
        async with _client(session) as reader:
            fresh = await reader.get('/skus/overview', params={'export_xlsx':True})
        book = load_workbook(BytesIO(fresh.content))
        book.active['B2'] = '不能覆盖名称'
        book.active['C2'] = '不能覆盖规格'
        for col in 'EFG':  # 基本售价、成本价和库存均不允许通过包装表更新
            book.active[col + '2'] = 9876
        book.active['K2'] = 14.5
        book.active['L2'] = '   '
        book.active['N2'] = None
        out = BytesIO()
        book.save(out)
        files = {'file':('sku.xlsx',out.getvalue())}
        partial = (await client.post(url, files=files)).json()['data']
        assert partial['details'] == [['00101', '外箱长(cm)', 12.5, 14.5]]
        assert partial['overwritten'] == 1 and partial['filled'] == 0
        # 已打开的旧页面即使发送全量替换参数，也不能清空已有数据。
        legacy = (await client.post(url+'?replace=true', files=files)).json()['data']
        assert legacy == partial and legacy['cleared'] == 0
        assert sku.carton_qty == 5 and sku.carton_length == 125
        result = await client.post(url+'?replace=true&apply=true', files=files)
        assert result.status_code == 200 and sku.carton_length == 145
        assert sku.carton_qty == 5 and sku.carton_width == 105

        assert sku.name == '=123' and sku.specification == '原规格'
        async with _client(session) as reader:
            updated = await reader.get('/skus/overview', params={'export_xlsx':True})
        exported = load_workbook(BytesIO(updated.content)).active
        for col in 'EFG':
            assert exported[col + '2'].value == sheet[col + '2'].value


@pytest.mark.anyio
async def test_packaging_checks_external_authority_before_replace(catalog):
    from app.core.errors import AppError
    from app.modules.product.model import SkuFieldAuthority
    from app.modules.product.router import _check_sku_editable
    db, session = catalog
    product = Product(name='产品')
    session.add(product)
    await session.flush()
    sku = Sku(product_id=product.id, name='原名称', sku_code='0001', jst_id='J1', carton_qty=10)
    session.add(sku)
    await session.flush()
    session.add(SkuFieldAuthority(sku_id=sku.id, field_name='carton_qty', source_verified=True,
                                  source_system='JST', authority='JST'))
    await session.commit()
    for change in [{'carton_qty': None}, {'carton_qty': 20}, {'name': '改名'}, {'unit_net_weight': 2}]:
        with pytest.raises(AppError):
            await _check_sku_editable(session, sku, change)
    await _check_sku_editable(session, sku, {'carton_width': Decimal('110')})


@pytest.mark.anyio
async def test_overview_supplement_photo_and_inline_packaging(catalog):
    from app.core.errors import register_exception_handlers
    from app.modules.file.model import BusinessFile, FileRecord
    from app.core.audit import AuditLog
    from sqlalchemy import select
    db, session = catalog
    from app.modules.product.model import SkuBundleComponent
    for table in (SkuWarehouseStock, BusinessFile, FileRecord, SkuBundleComponent):
        table.__table__.create(db.get_bind(), checkfirst=True)
    p = Product(name='成品')
    photo = FileRecord(object_key='photo', file_name='photo.jpg', mime_type='image/jpeg')
    db.add_all([p, photo])
    db.flush()
    sku = Sku(product_id=p.id, sku_code='012', name='浴桶', status='active')
    db.add(sku)
    db.flush()
    db.add(BusinessFile(business_type='sku', business_id=sku.id, file_id=photo.id, category='sku_photo'))
    db.commit()
    client = _client(session)
    app = client._transport.app
    register_exception_handlers(app)
    async with client:
        assert (await client.get('/skus/overview?issue=image')).json()['data']['total'] == 1
        app.dependency_overrides[get_current_user] = lambda: make_user(
            1, roles=(), permissions={'product:view', 'file:view'})
        assert (await client.get('/skus/overview?issue=image')).json()['data']['total'] == 1
        row = (await client.get('/skus/overview')).json()['data']['items'][0]
        assert not row.get('supplement_image_id') and not row['source_image_url']
        url = f'/skus/{sku.id}/packaging'
        for key in ('name', 'unit_net_weight', 'unit_cost', 'unit_gross_weight'):
            assert (await client.patch(url, json={key: '1', 'expected_fields': {key: None}})).status_code == 422
        assert (await client.patch(url, json={'carton_qty': 5})).status_code == 422
        payload = {'carton_qty': 5, 'expected_fields': {'carton_qty': None}}
        assert (await client.patch(url, json=payload)).status_code == 200
        assert (await client.patch(url, json={**payload, 'carton_qty': 6})).status_code == 409
        assert sku.carton_qty == 5 and db.scalar(select(AuditLog)).operator_id == 1

        for group in ('bulk', 'carton'):
            keys = [group + '_' + axis for axis in ('length', 'width', 'height')]
            original = dict(zip(keys, [111111110, 222220, 33330]))
            blank = dict.fromkeys(keys)
            assert (await client.patch(url, json={**original, 'expected_fields': blank})).status_code == 200
            clear = {**blank, 'expected_fields': {k: str(v) for k,v in original.items()}}
            assert (await client.patch(url, json=clear)).status_code == 200
            assert all(getattr(sku,k) is None for k in keys) and sku.carton_qty == 5
            assert (await client.patch(url, json=clear)).status_code == 200
            assert (await client.patch(url, json={**original, keys[0]: 300, 'expected_fields': blank})).status_code == 200
            assert (await client.patch(url, json=clear)).status_code == 409


@pytest.mark.anyio
async def test_jst_missing_photo(catalog, tmp_path, monkeypatch):
    import io
    from PIL import Image
    from app.core.config import settings
    from app.core.errors import register_exception_handlers
    from app.modules.product import router as routes
    monkeypatch.setattr(settings, 'file_root', str(tmp_path))
    monkeypatch.setattr(settings, 'jst_product_sync_enabled', True)
    db, session = catalog
    p = Product(name='成品', jst_style_code='A', source_image_url='https://example.org/style.jpg')
    db.add(p)
    db.flush()
    sku = Sku(product_id=p.id, sku_code='012', jst_id='42', name='成品')
    db.add(sku)
    db.commit()
    client = _client(session)
    app = client._transport.app
    register_exception_handlers(app)
    calls = []
    def send(root, args):
        calls.append(args)
        return 'unknown' if len(calls) == 1 else 'confirmed'
    monkeypatch.setattr(routes, '_send_photo', send)
    buf = io.BytesIO()
    Image.new('RGB', (4,4)).save(buf, 'PNG')
    path = f'/skus/{sku.id}/jst-photo?code=012'
    files = {'file': ('sku.png', buf.getvalue())}
    async with client:
        app.dependency_overrides[get_current_user] = lambda: make_user(
            1, roles=(), permissions={'product:manage','product:view'})
        assert (await client.post(path, files=files)).status_code == 403
        app.dependency_overrides[get_current_user] = lambda: make_user(
            1, roles=(), permissions={'product:manage','product:view','file:view','file:manage'})
        assert (await client.post(path, files={'file': ('x.png', b'x')})).status_code == 422
        assert (await client.post(path, files=files)).status_code == 409
        assert not sku.source_image_url
        assert (await client.post(path, files=files)).status_code == 200
        assert sku.source_image_url == calls[-1]['url']
        assert (await client.get(sku.source_image_url.split('/api/v1')[1])).content.startswith(b'\xff\xd8')
        assert (await client.post(path, files=files)).status_code == 409
        assert len(calls) == 2
        original = sku.source_image_url
        style_path = f'/products/{p.id}/jst-photo?code='
        assert (await client.post(style_path+'B', files=files)).status_code == 409
        assert (await client.post(style_path+'A', files=files)).status_code == 200
        assert calls[-1]['style_photo'] and calls[-1]['code'] == '012'
        assert p.jst_style_image_url == calls[-1]['url']
        assert sku.source_image_url == original
        assert (await client.post(style_path+'A', files=files)).status_code == 409
        assert len(calls) == 3


def test_photo_bridge():
    from app.modules.product.jst_photo import transfer
    from unittest.mock import Mock
    url = 'https://crm.mandla.cn/api/v1/sku-photos/' + 'a'*64 + '.jpg'
    c = Mock()
    item = dict(sku_id='01', i_id='A', autoid=12, name='X')
    c.query_sku.return_value = dict(datas=[dict(item, pic='old')])
    assert transfer(c,'01','A','12',url) == 'occupied'
    c._signed_request.assert_not_called()
    c.query_sku.side_effect = [dict(datas=[item]), dict(datas=[dict(item, pic=url)])]
    master = dict(i_id='A', name='系列', pic='公共图')
    c.query_mall_items.side_effect = [
        dict(datas=[dict(master, skus=[item])]),
        dict(datas=[dict(master, skus=[dict(item, pic=url)])]),
    ]
    c._signed_request.return_value = dict(datas=[dict(is_success=True,sku_id='01')])
    assert transfer(c,'01','A','12',url) == 'confirmed'
    c._signed_request.assert_called_once_with('POST','jushuitan.itemsku.upload',
        {'items':[dict(sku_id='01', i_id='A', name='X', sku_pic=url)]}, log_to_db=False)


@pytest.mark.anyio
async def test_recommendation_recent_distinct_visits_and_verified_images(catalog):
    from datetime import UTC, datetime, timedelta
    from sqlalchemy import select
    from app.modules.product.model import SkuInterest
    from app.modules.file.model import BusinessFile, FileRecord
    from app.core.errors import register_exception_handlers

    db, session = catalog
    for table in (SkuWarehouseStock, SkuInterest, BusinessFile, FileRecord):
        table.__table__.create(db.get_bind(), checkfirst=True)
    p = Product(name='商品', jst_style_code='A', source_image_url='https://example.org/other.jpg')
    db.add(p)
    db.flush()
    a, b, c = [Sku(product_id=p.id, sku_code=k, name=k, jst_id=str(i),
                   jst_enabled=1 if i < 3 else -1) for i,k in enumerate(['A','B','C'],1)]
    db.add_all([a,b,c])
    db.flush()
    db.add(SkuInterest(sku_id=a.id, employee_id=1, seen_at=datetime.now(UTC)-timedelta(days=31)))
    db.commit()
    async with _client(session) as client:
        app = client._transport.app
        register_exception_handlers(app)
        url = '/skus/overview?sort=recommended'
        first = (await client.get(url)).json()['data']['items']
        assert [r['sku_code'] for r in first] == ['A','B']
        assert first[0]['product_image_url'] is None
        assert (await client.post(f'/skus/{c.id}/interest')).status_code == 404
        hit = f'/skus/{b.id}/interest'
        assert (await client.post(hit)).status_code == 200
        assert (await client.post(hit)).status_code == 200
        assert len(db.scalars(select(SkuInterest)).all()) == 1
        app.dependency_overrides[get_current_user] = lambda: make_user(2, roles=(), permissions={'product:view'})
        assert (await client.post(hit)).status_code == 200
        assert (await client.post(f'/skus/{a.id}/interest')).status_code == 200
        assert len(db.scalars(select(SkuInterest)).all()) == 3
        p.jst_style_image_url = 'https://example.org/style.png'
        photo = FileRecord(object_key='display', file_name='photo.jpg', mime_type='image/jpeg')
        db.add(photo)
        db.flush()
        db.add(BusinessFile(business_type='sku', business_id=b.id, file_id=photo.id, category='sku_display'))
        db.add(BusinessFile(business_type='sku', business_id=a.id, file_id=photo.id, category='real_photo'))
        db.commit()
        page = (await client.get(url+'&page_size=1')).json()['data']
        assert page['total'] == 2 and page['items'][0]['sku_code'] == 'B'
        assert page['items'][0]['product_image_url'] == p.jst_style_image_url
        assert not page['items'][0]['display_photo_id']
        assert not (await client.get(url)).json()['data']['items'][1]['real_photo_id']
        app.dependency_overrides[get_current_user] = lambda: make_user(2, roles=(), permissions={'product:view','file:view'})
        items = (await client.get(url)).json()['data']['items']
        assert items[0]['display_photo_id'] == photo.id and 'image' not in items[0]['issues']
        assert items[1]['real_photo_id'] == photo.id and 'image' in items[1]['issues']
        assert (await client.get(url+'&issue=image')).json()['data']['total'] == 1


@pytest.mark.anyio
async def test_active_product_tab_excludes_discontinued_and_deleted_codes(catalog):
    from datetime import UTC, datetime
    db, session = catalog
    p, q, empty = Product(name='混合'), Product(name='停产'), Product(name='新款')
    db.add_all([p, q, empty])
    db.flush()
    db.add_all([
        Sku(product_id=p.id, sku_code='CURRENT', name='新品', status='active'),
        Sku(product_id=p.id, sku_code='OLD', name='老款', status='active', jst_enabled=-1),
        Sku(product_id=q.id, sku_code='STOP', name='停产', status='disabled', jst_enabled=-1),
        Sku(product_id=q.id, sku_code='GONE', name='移除', deleted_at=datetime.now(UTC)),
    ])
    db.commit()
    async with _client(session) as client:
        url = '/products?available_only=true'
        rows = (await client.get(url)).json()['data']['items']
        assert {r['id']: r['sku_count'] for r in rows} == {p.id:1, empty.id:0}
        assert (await client.get(url+'&keyword=OLD')).json()['data']['total'] == 0
        assert (await client.get('/products?keyword=OLD')).json()['data']['total'] == 1


@pytest.mark.anyio
async def test_product_card_history_scope_and_redaction(catalog):
    from app.core.audit import write_audit
    from app.core.errors import register_exception_handlers
    from app.modules.user.model import Department, User

    db, session = catalog
    for model in (Department, User):
        model.__table__.create(db.get_bind(), checkfirst=True)
    db.add(User(id=3, username='editor', name='小王', password_hash='unused'))
    a, b = Product(name='甲'), Product(name='乙')
    db.add_all([a, b])
    db.flush()
    first, other, foreign = [Sku(name=code, sku_code=code, product_id=parent.id)
                             for code, parent in [('A', a), ('B', a), ('C', b)]]
    db.add_all([first, other, foreign])
    db.flush()
    from app.modules.settings.model import DictionaryItem
    db.add_all([DictionaryItem(type='product_category', code='accessories', label='配件'),
                DictionaryItem(type='product_style_category', code='style_060', label='充气泵', enabled=False)])
    for i in range(9):
        await write_audit(session, operator_id=3, business_id=a.id, business_type='product',
                          action='update', before={'remark': str(i)}, after={'remark': str(i+1)})
    await write_audit(session, operator_id=None, business_id=a.id, business_type='product',
                      action='update', before={'product_category_code': None, 'style_category_code': 'retired'},
                      after={'product_category_code': 'accessories', 'style_category_code': 'style_060'})
    for sku in (first, other, foreign):
        await write_audit(session, operator_id=3, business_id=sku.id, business_type='sku',
                          action='update', ip='192.0.2.1', before={'carton_length': 125, 'unit_cost': 5},
                          after={'carton_length': 145, 'unit_cost': 7, 'control_price': 12})
    await write_audit(session, operator_id=3, business_id=first.id, business_type='sku',
                      action='clear_sku_code', before={'sku_code': 'A'}, after={'sku_code': None})
    await session.commit()
    app = FastAPI(default_response_class=DecimalJSONResponse)
    register_exception_handlers(app)
    app.include_router(router)
    app.dependency_overrides[get_db] = lambda: session
    app.dependency_overrides[get_current_user] = lambda: make_user(1, permissions={'product:view'})
    path = f'/products/{a.id}/history'
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
        response = await client.get(path, params={'sku_id': first.id})
        assert response.status_code == 200, response.text
        assert all(k not in response.text for k in ('unit_cost', 'control_price', '192.0.2.1', 'before_data'))
        data = response.json()['data']
        assert data['has_more'] and len(data['items']) == 10
        deleted, packing = data['items'][:2]
        assert data['items'][2]['changes'] == [
            {'label': '产品分类', 'old': '未维护', 'new': '配件'},
            {'label': '款式分类', 'old': '分类名称已不可用', 'new': '充气泵'},
        ]
        assert deleted['operator'] == '小王' and deleted['changes'][0]['new'] == '未维护'
        assert packing['changes'] == [{'label': '外箱长（cm）', 'old': '12.5', 'new': '14.5'}]
        last = (await client.get(path, params={'sku_id': first.id, 'page': 2})).json()['data']
        assert not last['has_more'] and len(last['items']) == 2
        assert not (await client.get(path)).json()['data']['has_more']
        assert (await client.get(path, params={'sku_id': foreign.id})).status_code == 404
        app.dependency_overrides[get_current_user] = lambda: make_user(1)
        assert (await client.get(path)).status_code == 403


def test_local_display_upload_closed_without_affecting_other_attachments():
    from app.core.errors import AppError
    from app.modules.file.router import _attachment_category
    with pytest.raises(AppError, match='聚水潭'):
        _attachment_category('sku', 'sku_display')
    assert _attachment_category('sku', 'packaging_photo') == 'packaging_photo'


@pytest.mark.parametrize('extra,expected', [({'pic': 'old'}, 'occupied'), ({'name': '其他'}, 'blocked'),
                                            ({'i_id': 'B'}, 'blocked'), ({'sku_id': '02'}, 'blocked')])
def test_photo_rechecks_exact_child(extra, expected):
    from app.modules.product.jst_photo import transfer
    from unittest.mock import Mock
    client = Mock()
    item = dict(sku_id='01', i_id='A', autoid=12, name='X')
    client.query_sku.return_value = dict(datas=[item])
    client.query_mall_items.return_value = dict(datas=[dict(i_id='A', skus=[dict(item, **extra)])])
    url = 'https://crm.mandla.cn/api/v1/sku-photos/' + 'a'*64 + '.jpg'
    assert transfer(client, '01', 'A', '12', url) == expected
    client._signed_request.assert_not_called()


def test_style_photo_bridge(monkeypatch):
    from app.modules.product import jst_photo
    from unittest.mock import Mock
    monkeypatch.setattr(jst_photo.time, 'sleep', lambda _: None)
    url = 'https://crm.mandla.cn/api/v1/sku-photos/' + 'a'*64 + '.jpg'
    client = Mock()
    child = dict(sku_id='01', i_id='A', autoid=12, name='X', pic='existing')
    other = dict(child, sku_id='02')
    master = dict(i_id='A', name='series', skus=[child, other])
    client.query_sku.return_value = dict(datas=[child])
    client._signed_request.return_value = dict(datas=[dict(is_success=True,sku_id='01')])
    read = client.query_mall_items
    read.return_value = dict(datas=[dict(master, pic='occupied')])
    args = (client, '01', 'A', '12', url)
    assert jst_photo.transfer(*args, style_photo=True) == 'occupied'
    client._signed_request.assert_not_called()
    read.side_effect = [dict(datas=[master]), dict(datas=[dict(master, pic=url)])]
    assert jst_photo.transfer(*args, style_photo=True) == 'confirmed'
    assert client._signed_request.call_args.args[2] == {'items': [dict(sku_id='01', i_id='A', name='X', pic=url)]}
    changed = dict(master, pic=url, skus=[child, dict(other, pic=url)])
    read.side_effect = [dict(datas=[master])] + [dict(datas=[changed])]*2
    assert jst_photo.transfer(*args, style_photo=True) == 'unknown'


@pytest.mark.anyio
async def test_overview_filters_each_warehouse_before_pagination_and_export(catalog):
    from datetime import UTC, datetime
    from io import BytesIO
    from openpyxl import load_workbook

    db, session = catalog
    SkuWarehouseStock.__table__.create(db.get_bind(), checkfirst=True)
    product = Product(name='库存核对')
    session.add(product)
    await session.flush()
    for code, values in [('A', (15, -2)), ('B', (0, None)), ('C', ())]:
        sku = Sku(product_id=product.id, sku_code=code, name=code, status='active')
        session.add(sku)
        await session.flush()
        for warehouse, qty in zip(('13673110', '13708115'), values):
            session.add(SkuWarehouseStock(sku_id=sku.id, warehouse_code=warehouse, qty=qty,
                                          order_lock=1, pick_lock=1, synced_at=datetime.now(UTC)))
    await session.commit()
    async with _client(session) as client:
        for state, codes in [('positive', {'A'}), ('negative', {'A'}), ('zero', {'B'}), ('missing', {'B', 'C'})]:
            params = {'stock_state': state, 'page_size': 1}
            result = (await client.get('/skus/overview', params=params)).json()['data']
            assert result['total'] == len(codes)
            assert result['items'][0]['sku_code'] in codes
            if state == 'negative':
                assert Decimal(result['items'][0]['known_remaining_qty']) == 11
            export = await client.get('/skus/overview', params={**params, 'export_xlsx': True})
            sheet = load_workbook(BytesIO(export.content)).active
            assert {cell.value for cell in sheet['A'][1:]} == codes


@pytest.mark.anyio
async def test_remaining_stock_subtracts_orders_only_and_preserves_unknowns(catalog):
    from datetime import UTC, datetime

    db, session = catalog
    SkuWarehouseStock.__table__.create(db.get_bind(), checkfirst=True)
    product = Product(name='现货核对')
    session.add(product)
    await session.flush()
    cases = [
        ('3203ZYSG', 121, 4, 4, 117),
        ('B2201ZDH-B', 196, 150, 147, 46),
        ('3203FZYSG', -16, 2, 1, -18),
        ('ZERO', 0, 0, None, 0),
        ('UNKNOWN', 10, None, 1, None),
        ('MISSING', None, 0, 0, None),
        ('PART', Decimal('1.125'), Decimal('0.25'), None, Decimal('0.875')),
    ]
    for code, qty, orders, pending, _ in cases:
        sku = Sku(product_id=product.id, sku_code=code, name=code, status='active')
        session.add(sku)
        await session.flush()
        session.add(SkuWarehouseStock(sku_id=sku.id, warehouse_code='13673110', qty=qty,
                                      order_lock=orders, pick_lock=pending, synced_at=datetime.now(UTC)))
    await session.commit()
    async with _client(session) as client:
        result = (await client.get('/skus/overview')).json()['data']
        rows = {r['sku_code']: r for r in result['items']}
        for code, _, _, _, expected in cases:
            row = rows[code]
            assert row['warehouses']['13708115']['remaining_qty'] is None
            for value in (row['known_remaining_qty'], row['warehouses']['13673110']['remaining_qty']):
                if expected is None:
                    assert value is None
                else:
                    assert Decimal(value) == expected


@pytest.mark.anyio
async def test_issue_filters_match_displayed_flags_for_prices_stocks_and_inherited_fields(catalog):
    from datetime import datetime, timedelta, UTC
    from app.core.timebase import today_business
    from app.modules.file.model import BusinessFile, FileRecord
    from app.modules.product.model import SkuBundleComponent
    from app.modules.product.stocks import WAREHOUSES
    from app.modules.product.sku_sheet import LABELS

    db, session = catalog
    for model in (SkuWarehouseStock, SkuBundleComponent, BusinessFile, FileRecord):
        model.__table__.create(db.get_bind(), checkfirst=True)
    db.add(Product(id=1, name='测试商品'))
    db.add_all([
        Sku(id=1, product_id=1, name='折叠浴桶', sku_code='A', source_image_url='main.jpg',
            unit_net_weight=2, unit_gross_weight=3, bulk_length=10, bulk_width=10, bulk_height=10,
            carton_length=30, carton_width=30, carton_height=30, carton_qty=8),
        Sku(id=2, product_id=1, name='收纳袋', sku_code='B', unit_net_weight=1,
            unit_gross_weight=0, manual_fields={'crm_cover_key': 'COVER'}),
        Sku(id=3, product_id=1, name='浴桶组合', sku_code='C', jst_bundle_code='C', unit_gross_weight=2),
        Sku(id=4, product_id=1, name='折叠浴桶', sku_code='D', manual_fields={'packing_parent': 1}),
    ])
    db.flush()
    for code in ('A', 'B'):
        db.add(SkuBundleComponent(bundle_sku_id=3, component_code=code, quantity=1))
    today = today_business()
    for idx, (sku_id, factory, price, opts) in enumerate([
        (1, 20, 30, {}), (1, None, 30, {}), (1, 20, 30, {'stopped_at': datetime.now(UTC)}),
        (2, 0, 0, {}), (3, 15, 20, {'effective_from': today + timedelta(days=1)}),
        (4, 10, 50, {'effective_to': today - timedelta(days=1)}), (4, 10, None, {}),
    ], 1):
        db.add(ProductCost(id=idx, sku_id=sku_id, factory_cost=factory, sale_price=price,
                           **{'effective_from': today - timedelta(days=2), **opts}))
    for sku_id, values in enumerate(((2, -2), (5, None), (None, None), (-2, None)), 1):
        for code, qty in zip(WAREHOUSES, values):
            db.add(SkuWarehouseStock(sku_id=sku_id, warehouse_code=code, qty=qty, synced_at=datetime.now(UTC)))
    db.commit()
    async with _client(session) as client:
        for can_view_files in (False, True):
            permissions = {'product:view', 'file:view'} if can_view_files else {'product:view'}
            client._transport.app.dependency_overrides[get_current_user] = lambda: make_user(2, permissions=permissions)
            full = (await client.get('/skus/overview?sort=code')).json()['data']['items']
            assert [r['sku_code'] for r in full if 'stock' in r['issues']] == ['A', 'D']
            assert 'image' not in full[2]['issues'] and 'box' not in full[2]['issues']
            assert 'abnormal' in full[2]['issues'] and 'box' in full[3]['issues']
            for issue in [*LABELS, 'sale_price,stock', 'cost,sale_price', 'image,box,cost', 'gross,abnormal,stock']:
                expected = [r for r in full if set(issue.split(',')).intersection(r['issues'])]
                filtered = (await client.get('/skus/overview', params={'issue': issue, 'sort': 'code'})).json()['data']
                assert filtered['total'] == len(expected), issue
                assert filtered['items'] == expected, issue


@pytest.mark.anyio
async def test_issue_paging_only_builds_current_page_across_scan_boundary(catalog, monkeypatch):
    from app.modules.product import service

    db, session = catalog
    SkuWarehouseStock.__table__.create(db.get_bind(), checkfirst=True)
    db.add(Product(id=1, name='同系列'))
    db.bulk_insert_mappings(Sku, [
        dict(id=i, product_id=1, name='商品', sku_code=str(i)) for i in range(1, 6007)
    ])
    db.commit()
    serialized = []
    original = service.serialize_sku

    def record(sku, **kwargs):
        serialized.append(sku.id)
        return original(sku, **kwargs)

    monkeypatch.setattr(service, "serialize_sku", record)
    async with _client(session) as client:
        for issue in ('sale_price', 'image', 'box', 'cost,net'):
            serialized.clear()
            page = (await client.get('/skus/overview', params={
                'page': 301, 'page_size': 20, 'issue': issue, 'sort': 'newest',
            })).json()['data']
            assert page['total'] == 6006
            assert serialized == [6, 5, 4, 3, 2, 1] == [r['id'] for r in page['items']]


@pytest.mark.anyio
async def test_missing_image_and_box_reuse_component_rows_and_respect_alias_conflicts(catalog):
    from datetime import datetime, UTC
    from sqlalchemy import event
    from app.modules.product.model import SkuBundleComponent, SkuIdentitySource

    db, session = catalog
    for model in (SkuBundleComponent, SkuWarehouseStock):
        model.__table__.create(db.get_bind(), checkfirst=True)
    db.add(Product(id=1, name='浴桶'))
    db.add_all([
        Sku(id=1, product_id=1, name='浴桶', sku_code='A', source_image_url='a.jpg',
            bulk_length=10, bulk_width=10, bulk_height=10,
            carton_length=30, carton_width=30, carton_height=30, carton_qty=8),
        Sku(id=2, product_id=1, name='收纳袋', sku_code='B'),
    ])
    db.flush()
    now = datetime.now(UTC)
    for code, sku_id in [('A', 1), ('OLD', 1), ('B', 1)]:
        db.add(SkuIdentitySource(system_type='JST', shop_id='*', external_code=code, sku_id=sku_id,
                                 match_status='renamed', first_seen_at=now, last_seen_at=now))
    db.bulk_insert_mappings(Sku, [
        dict(id=i, product_id=1, name='组合', sku_code=str(i), jst_bundle_code=str(i))
        for i in range(3, 1103)
    ])
    db.bulk_insert_mappings(SkuBundleComponent, [
        dict(bundle_sku_id=i, component_code='B' if i == 1102 else 'OLD' if i % 2 else 'A', quantity=1)
        for i in range(3, 1103)
    ])
    db.commit()
    queries = []
    event.listen(db.get_bind(), 'before_cursor_execute', lambda *args: queries.append(args[2]))
    async with _client(session) as client:
        for issue, total in [('image', 1), ('image,box', 1100)]:
            queries.clear()
            page = (await client.get('/skus/overview', params={
                'issue': issue, 'sku_type': 'bundle', 'sort': 'newest',
            })).json()['data']
            # 单件组合可继承主图，不能继承浴桶套装的箱规。编码冲突不继承。
            assert page['total'] == total
            assert page['items'][0]['main_image_url'] is None
            if total > 1:
                assert {item['main_image_url'] for item in page['items'][1:]} == {'a.jpg'}
            # 筛选和当前页展示各一次，不按每 500 行重复读取组成和别名。
            for table in ('sku_bundle_components', 'sku_identity_sources'):
                assert sum(f'FROM {table}' in sql for sql in queries) == 2
