import io

import pytest
from PIL import Image
from sqlalchemy import select

from app.core.config import settings
from app.core.deps import get_current_user
from app.core.errors import register_exception_handlers
from app.modules.file.model import BusinessFile, FileRecord
from app.modules.product import jst_sync
from app.modules.product.model import Sku, SkuWarehouseStock
from conftest import make_user
from test_jst_product_sync import catalog, record
from test_product_bundles import bundles, bundle
from test_product_sku_overview import _client


@pytest.mark.anyio
async def test_combination_images(bundles, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, 'file_root', str(tmp_path))
    db, session = bundles
    for table in (SkuWarehouseStock, BusinessFile, FileRecord):
        table.__table__.create(db.get_bind(), checkfirst=True)
    await jst_sync.apply_records(session, [record(name='蓝色浴桶'), record(2, name='普通浴袋')])
    kit = bundle(pic='', items=[{'src_sku_id':'SKU-1','qty':1}, {'src_sku_id':'SKU-2','qty':1}])
    await jst_sync.apply_records(session, [kit], kind='bundle')
    main, extra, pack = db.scalars(select(Sku).order_by(Sku.id)).all()
    main.source_image_url = 'https://example.org/blue.jpg'
    extra.source_image_url = 'https://example.org/bag.jpg'
    db.commit()
    client = _client(session)
    app = client._transport.app
    register_exception_handlers(app)
    buf = io.BytesIO()
    Image.new('RGB', (4,4)).save(buf, 'PNG')
    files = {'file': ('test.png', buf.getvalue())}
    async with client:
        async def view():
            response = await client.get('/skus/overview?sku_type=bundle')
            return response.json()['data']['items'][0]
        assert (await view())['main_image_url'] == main.source_image_url
        assert not (await client.get('/skus/overview?sku_type=bundle&issue=image')).json()['data']['total']
        main.source_image_url = None
        db.commit()
        assert 'image' in (await view())['issues']
        main.source_image_url = 'https://example.org/new.jpg'
        extra.name = '第二个浴桶'
        db.commit()
        assert not (await view())['main_image_url']
        extra.name = '普通浴袋'
        pack.source_image_url = 'https://example.org/pack.jpg'
        db.commit()
        assert not (await view())['main_image_url']
        pack.source_image_url = None
        db.commit()
        assert (await view())['main_image_url'] == main.source_image_url
        path = f'/crm-covers/products/{pack.product_id}?code=KITS'
        assert (await client.post(path, files=files)).status_code == 403
        app.dependency_overrides[get_current_user] = lambda: make_user(
            1, roles=(), permissions={'product:manage','product:view','file:view','file:manage'})
        assert (await client.post(path.replace('KITS','OTHER'), files=files)).status_code == 409
        assert (await client.post(f'/crm-covers/products/{main.product_id}?code=STYLE-A', files=files)).status_code == 409
        for url in [path, f'/crm-covers/skus/{pack.id}?code={pack.sku_code}']:
            result = await client.post(url, files=files)
            assert result.status_code == 200, result.text
            assert (await client.post(url, files=files)).status_code == 409
            assert (await client.get(url)).content.startswith(b'\xff\xd8')
        await jst_sync.apply_records(session, [kit], kind='bundle')
        await session.commit()
        assert (await client.get(path)).status_code == 200
        item = await view()
        assert item['has_crm_cover'] and not item['main_image_url'] and not item['source_image_url']
        assert 'image' not in item['issues']
        app.dependency_overrides[get_current_user] = lambda: make_user(1, roles=(), permissions={'product:view'})
        assert (await client.get(path)).status_code == 403


def test_bath_salt_does_not_change_packing():
    from app.modules.product.packing_links import image_main, main_tub
    tub = Sku(name='折叠浴桶白色巴鲁狮')
    salt = Sku(name='沐浴用品浴盐')
    lid = Sku(name='70#浴桶【立体保温盖】蓝粉渐变72CM')
    rows = [{'sku_id':1,'quantity':'5'}, {'sku_id':2,'quantity':'1'}, {'sku_id':3,'quantity':'1'}]
    lookup = {1:salt,2:tub,3:lid}
    assert image_main(rows, lookup) is tub
    assert main_tub([(salt,5),(tub,1),(lid,1)]) is None
    assert image_main(rows[1:2], lookup) is tub
    assert image_main(rows, {1:salt,2:tub}) is None
    assert image_main(rows, {1:salt,2:tub,3:Sku(name='另一款浴桶')}) is None


@pytest.mark.anyio
async def test_bundle_product_cover_precedence(bundles):
    from app.modules.product.model import Product
    from app.modules.product.service import product_display_details
    db, session = bundles
    await jst_sync.apply_records(session, [record(name='浴桶'), record(2, name='普通浴袋')])
    await jst_sync.apply_records(session, [bundle(pic='', items=[
        {'src_sku_id':'SKU-1','qty':1}, {'src_sku_id':'SKU-2','qty':1}])], kind='bundle')
    main, _, pack = db.scalars(select(Sku).order_by(Sku.id)).all()
    product = db.get(Product, pack.product_id)
    async def preview():
        return (await product_display_details(session, [product], available_only=True))[product.id]
    main.source_image_url = 'https://example.org/blue.jpg'
    assert (await preview())['preview_url'] == main.source_image_url
    pack.manual_fields = {'crm_cover_key':'a'*64}
    assert (await preview())['preview_sku_id'] == pack.id
    pack.source_image_url = 'https://example.org/kit.jpg'
    assert (await preview())['preview_url'] == pack.source_image_url
    product.jst_style_image_url = 'https://example.org/style.jpg'
    info = await preview()
    assert info['source_image_url'] == product.jst_style_image_url and not info.get('preview_url')
