from datetime import datetime, UTC
import pytest
from sqlalchemy import select
from app.modules.product.jst_catalog_read import read_style_info, read_style_names
from app.modules.product.jst_sync import apply_records, fill_product_style_name
from app.modules.product.model import Product, Sku
from app.modules.product.service import serialize_product
from app.modules.product.field_overrides import mark_manual_override
from test_jst_product_sync import catalog, record


def test_style_info_keeps_product_image_separate_from_child_sku():
    class Client:
        def query_mall_items(self, **kwargs):
            return {'data': {'has_next': False, 'datas': [{
                'i_id': 'A', 'name': '塑料泡脚桶',
                'pic': 'https://example.org/style.png',
                'skus': [{'pic': 'https://example.org/sku.png'}],
            }]}}
    assert read_style_info(Client(), ['A']) == {
        'A': {
            'name': '塑料泡脚桶',
            'image': 'https://example.org/style.png',
            'images': ['https://example.org/style.png'],
        },
    }
    assert read_style_names(Client(), ['A']) == {'A': '塑料泡脚桶'}


@pytest.mark.anyio
async def test_product_image_uses_style_image_and_keeps_it_when_sku_image_changes(catalog):
    db, s = catalog
    await apply_records(s, [record(
        pic='https://example.org/sku.png',
        style_image='https://example.org/style.png',
    )])
    await s.commit()
    product = db.scalars(select(Product)).one()
    sku = db.scalars(select(Sku)).one()
    assert product.source_image_url == 'https://example.org/style.png'
    assert product.jst_style_image_url == 'https://example.org/style.png'
    assert sku.source_image_url == 'https://example.org/sku.png'

    # A child SKU image changing must not replace the style image.
    await apply_records(s, [record(pic='https://example.org/sku-2.png')])
    await s.commit()
    assert product.source_image_url == 'https://example.org/style.png'
    assert product.jst_style_image_url == 'https://example.org/style.png'

    # A new style image is allowed to replace the old style image.
    await apply_records(s, [record(
        pic='https://example.org/sku-2.png',
        style_image='https://example.org/style-2.png',
    )])
    await s.commit()
    assert product.source_image_url == 'https://example.org/style-2.png'
    assert product.jst_style_image_url == 'https://example.org/style-2.png'

    await apply_records(s, [record(style_name='聚水潭款式', pic='https://example.org/sku-2.png')])
    await s.commit()
    assert serialize_product(product)['jst_style_image_url'] is None
    assert product.source_image_url == 'https://example.org/style-2.png'


@pytest.mark.anyio
async def test_legacy_preview_becomes_style_image_only_after_parent_confirms_it(catalog):
    db, s = catalog
    legacy_image = 'https://example.org/old-sku.png'
    await apply_records(s, [record(pic='https://example.org/current-sku.png')])
    product = db.scalars(select(Product)).one()
    product.source_image_url = legacy_image
    mark_manual_override(product, 'name', user_id=9)
    await s.commit()

    assert serialize_product(product)['jst_style_image_url'] is None

    await apply_records(s, [record(
        pic='https://example.org/current-sku.png',
        style_name='聚水潭款式',
        style_image=legacy_image,
    )])
    await s.commit()
    payload = serialize_product(product)
    assert payload['jst_style_image_url'] == legacy_image
    assert payload['manual_fields']['fields']['name']['by'] == 9


def test_style_names_batched_parent_name_not_first_child():
    class Client:
        calls=[]
        def query_mall_items(self, **kwargs):
            self.calls.append(kwargs)
            return {'data': {'has_next': False, 'datas': [
                {'i_id': code, 'name': '塑料泡脚桶', 'skus': [{'name':'橙色盖子'}]}
                for code in kwargs['i_ids']]}}
    client=Client()
    assert len(read_style_names(client,[str(i) for i in range(43)]))==43
    assert [len(x['i_ids']) for x in client.calls]==[20,20,3]
    assert read_style_names(client,['008002'])=={'008002':'塑料泡脚桶'}


@pytest.mark.parametrize('data',[
    {'has_next':True,'datas':[]}, {'has_next':False,'datas':[{'i_id':'OTHER','name':'x'}]},
    {'has_next':False,'datas':[{'i_id':'A','name':''}]},
    {'has_next':False,'datas':[{'i_id':'A','name':'x'},{'i_id':'A','name':'y'}]},
])
def test_style_name_response_cannot_update_wrong_or_incomplete_parent(data):
    class Client:
        def query_mall_items(self,**kwargs):return data
    with pytest.raises(ValueError):read_style_names(Client(),['A'])


@pytest.mark.anyio
async def test_initial_parent_name_placeholder_backfill_and_crm_category_retained(catalog):
    db,s=catalog
    await apply_records(s,[record(style_name='聚水潭正式产品名')]);await s.commit()
    p=db.scalars(select(Product)).one();sku=db.scalars(select(Sku)).one()
    assert p.name=='聚水潭正式产品名' and sku.name=='商品1'
    await apply_records(s,[record(style_name='后续来源名称')]);await s.commit()
    # 没有人工维护标记，聚水潭父名称变化直接覆盖。
    assert p.name=='后续来源名称'
    p.name='款式 STYLE-A';await s.commit()
    result=await apply_records(s,[record(style_name='补齐的正式名称')]);await s.commit()
    assert p.name=='补齐的正式名称' and result['updated']==1
    p.product_category_code='LOCAL';mark_manual_override(p,'product_category_code',user_id=9)
    p.name='人工确认名称';mark_manual_override(p,'name',user_id=9);await s.commit()
    await apply_records(s,[record(style_name='来源名')]);await s.commit()
    assert p.name=='来源名'
    assert p.product_category_code=='LOCAL'
    p.deleted_at=datetime.now(UTC);p.name='款式 STYLE-A'
    assert fill_product_style_name(p,'不应恢复') is False
    assert p.name=='款式 STYLE-A'


def test_preview_does_not_modify_model():
    product = Product(name='款式 A', jst_style_code='A')
    assert fill_product_style_name(product, '来源产品名', apply=False) is True
    assert product.name == '款式 A'
