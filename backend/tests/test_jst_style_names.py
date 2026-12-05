from datetime import datetime, UTC
import pytest
from sqlalchemy import select
from app.modules.product.jst_catalog_read import read_style_names
from app.modules.product.jst_sync import apply_records, fill_product_style_name
from app.modules.product.model import Product, Sku
from test_jst_product_sync import catalog, record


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
async def test_initial_parent_name_placeholder_backfill_and_manual_name_retained(catalog):
    db,s=catalog
    await apply_records(s,[record(style_name='聚水潭正式产品名')]);await s.commit()
    p=db.scalars(select(Product)).one();sku=db.scalars(select(Sku)).one()
    assert p.name=='聚水潭正式产品名' and sku.name=='商品1'
    await apply_records(s,[record(style_name='后续来源名称')]);await s.commit()
    assert p.name=='聚水潭正式产品名'
    p.name='款式 STYLE-A';await s.commit()
    result=await apply_records(s,[record(style_name='补齐的正式名称')]);await s.commit()
    assert p.name=='补齐的正式名称' and result['updated']==1
    p.name='人工确认名称';await s.commit()
    await apply_records(s,[record(style_name='来源名')]);await s.commit()
    assert p.name=='人工确认名称'
    p.deleted_at=datetime.now(UTC);p.name='款式 STYLE-A'
    assert fill_product_style_name(p,'不应恢复') is False
    assert p.name=='款式 STYLE-A'


def test_preview_does_not_modify_model():
    product = Product(name='款式 A', jst_style_code='A')
    assert fill_product_style_name(product, '来源产品名', apply=False) is True
    assert product.name == '款式 A'
