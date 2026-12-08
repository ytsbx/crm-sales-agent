# coding: utf-8
from datetime import datetime, UTC
import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import select, event
from app.core.database import get_db
from app.core.deps import get_current_user
from app.core.jsonio import DecimalJSONResponse
from app.modules.product.model import Product, Sku
from app.modules.product.service import product_display_details
from app.modules.product.router import router
from conftest import make_user
from test_jst_product_sync import catalog

@pytest.mark.anyio
async def test_display_uses_all_skus_without_writing_parent_or_reviving_deleted(catalog):
    db, session = catalog
    product = Product(name='款式 STYLE', jst_style_code='STYLE')
    session.add(product); await session.flush()
    for index, name in enumerate(['七巧浴桶【G版】70*65梦幻星空+浴袋', '七巧浴桶【G版】70*65梦幻星空+浴袋+收纳袋']):
        session.add(Sku(product_id=product.id, sku_code=f'KIT-{index}', name=name,
                        jst_bundle_code=f'KIT-{index}', status='active' if index else 'disabled', unit='件'))
    session.add(Sku(product_id=product.id, sku_code='DELETED', name='已删除的其他产品', deleted_at=datetime.now(UTC), unit='件'))
    await session.commit()
    data=(await product_display_details(session,[product]))[product.id]
    assert data['display_name']=='七巧浴桶 G版 70*65梦幻星空'
    assert data['sku_summary']=='2种配件组合' and data['sku_count']==2
    assert product.name=='款式 STYLE'
    assert db.scalars(select(Sku).where(Sku.sku_code=='DELETED')).one().deleted_at is not None

@pytest.mark.anyio
async def test_manual_name_preserved_single_kit_and_unrelated_names(catalog):
    db, session = catalog
    products=[Product(name='人工确认名称',jst_style_code='MANUAL'),Product(name='款式 SINGLE',jst_style_code='SINGLE'),Product(name='款式 MIXED',jst_style_code='MIXED')]
    db.add_all(products);await session.flush()
    for index,(p,name) in enumerate([(products[0],'来源其他名称'),(products[1],'气圈冰浴桶+手拉泵+气圈盖'),(products[2],'浴桶红色'),(products[2],'保温盖黄色')]):
        session.add(Sku(product_id=p.id,sku_code=str(index),name=name,unit='件',jst_bundle_code='SINGLE-KIT' if p==products[1] else None))
    await session.commit()
    statements=[]
    def collect(*args): statements.append(args[2])
    event.listen(db.get_bind(),'before_cursor_execute',collect)
    try: result=await product_display_details(session,products)
    finally: event.remove(db.get_bind(),'before_cursor_execute',collect)
    assert len(statements)==1
    assert result[products[0].id]['display_name']=='人工确认名称'
    assert result[products[1].id]['display_name']=='气圈冰浴桶'
    assert result[products[1].id]['sku_summary']=='搭配：手拉泵+气圈盖'
    assert result[products[2].id]['display_name']=='多规格商品'
    assert '浴桶红色' in result[products[2].id]['sku_summary'] and '保温盖黄色' in result[products[2].id]['sku_summary']

@pytest.mark.anyio
async def test_list_and_detail_return_same_read_only_display(catalog):
    db, session = catalog
    product=Product(name='款式 TEST',jst_style_code='TEST');session.add(product);await session.flush()
    session.add(Sku(product_id=product.id,sku_code='TEST',name='浴桶产品真实名称',unit='件'))
    await session.commit()
    app=FastAPI(default_response_class=DecimalJSONResponse);app.include_router(router)
    app.dependency_overrides[get_db]=lambda:session
    app.dependency_overrides[get_current_user]=lambda:make_user(1,roles=('admin',),permissions=())
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://test') as client:
        listed=(await client.get('/products')).json()['data']['items'][0]
        detail=(await client.get(f'/products/{product.id}')).json()['data']
    assert listed['display_name']==detail['display_name']=='浴桶产品真实名称'
    assert listed['name']==detail['name']=='款式 TEST'


@pytest.mark.anyio
async def test_product_search_splits_mixed_cjk_digit_and_code(catalog):
    db, session = catalog
    product = Product(name='款式 FUZZ', jst_style_code='FUZZ')
    session.add(product)
    await session.flush()
    session.add(Sku(
        product_id=product.id,
        sku_code='3343ZYSG-12-mt',
        name='七巧浴桶【方形】65*65*60cm梦幻紫色',
        unit='个',
    ))
    await session.commit()
    app = FastAPI(default_response_class=DecimalJSONResponse)
    app.include_router(router)
    app.dependency_overrides[get_db] = lambda: session
    app.dependency_overrides[get_current_user] = lambda: make_user(1, roles=('admin',), permissions=())
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
        for keyword in ('七巧65', '3343 12 mt', '七巧浴桶 65*65'):
            items = (await client.get('/products', params={'keyword': keyword})).json()['data']['items']
            assert product.id in {row['id'] for row in items}, keyword
