"""产品分类字典与列表筛选回归。

产品大类 / 款式分类是固定下拉字典：产品表只存 code，显示名读
`dictionary_items`。这里守住三件事：
1. 合法 code 能建、能改、能按 code 筛；
2. 未登记或已停用的 code 一律 400，不能把脏值写进产品表；
3. 列表返回的分类 code 与详情一致，供前端分类列显示；
4. 「未分类」哨兵能筛出两个分类字段为空的产品。
"""

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import select

from app.core.database import get_db
from app.core.deps import get_current_user
from app.core.errors import register_exception_handlers
from app.core.jsonio import DecimalJSONResponse
from app.modules.product.model import Product
from app.modules.product.router import router
from app.modules.settings.model import DictionaryItem
from conftest import make_user
from test_jst_product_sync import catalog


@pytest.fixture
def classified(catalog):
    db, session = catalog
    DictionaryItem.__table__.create(db.get_bind(), checkfirst=True)
    db.add_all([
        DictionaryItem(type="product_category", code="bathtub", label="浴桶", sort_no=10),
        DictionaryItem(type="product_style_category", code="one_click_fold_g", label="一键折叠G版", sort_no=10),
        DictionaryItem(type="product_style_category", code="disabled_style", label="已停用", enabled=False),
    ])
    db.commit()
    return db, session


def _api(session):
    app = FastAPI(default_response_class=DecimalJSONResponse)
    app.include_router(router)
    register_exception_handlers(app)
    app.dependency_overrides[get_db] = lambda: session
    app.dependency_overrides[get_current_user] = lambda: make_user(
        1, roles=("admin",), permissions=(),
    )
    return app


@pytest.mark.anyio
async def test_product_category_codes_are_validated_and_filterable(classified):
    db, session = classified
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_api(session)), base_url="http://test",
    ) as client:
        created = await client.post("/products", json={
            "name": "折叠浴桶",
            "product_category_code": "bathtub",
            "style_category_code": "one_click_fold_g",
        })
        assert created.status_code == 200
        product_id = created.json()["data"]["id"]
        assert created.json()["data"]["product_category_code"] == "bathtub"
        assert created.json()["data"]["style_category_code"] == "one_click_fold_g"

        filtered = (await client.get("/products?product_category=bathtub&page=1&page_size=20")).json()["data"]
        assert filtered["total"] == 1
        assert (await client.get("/products?style_category=one_click_fold_g")).json()["data"]["total"] == 1
        assert (await client.get("/products?product_category=inflatable_pool")).json()["data"]["total"] == 0

        unclassified = await client.post("/products", json={"name": "未分类产品"})
        assert unclassified.status_code in (400, 422)
        db.add(Product(name="未分类产品"))
        db.commit()
        uncategorized = (await client.get(
            "/products?product_category=__uncategorized__&page=1&page_size=20",
        )).json()["data"]
        assert uncategorized["total"] == 1
        assert uncategorized["items"][0]["name"] == "未分类产品"
        assert (await client.get(
            "/products?style_category=__uncategorized__&page=1&page_size=20",
        )).json()["data"]["total"] == 1

        updated = await client.patch(f"/products/{product_id}", json={
            "product_category_code": "bathtub",
            "style_category_code": "one_click_fold_g",
            "expected_fields": {
                "product_category_code": "bathtub",
                "style_category_code": "one_click_fold_g",
            },
        })
        assert updated.status_code == 200

        unknown = await client.patch(f"/products/{product_id}", json={
            "product_category_code": "not_in_dictionary",
            "expected_fields": {"product_category_code": "bathtub"},
        })
        assert unknown.status_code == 400
        assert "产品大类" in unknown.json()["message"]

        disabled = await client.patch(f"/products/{product_id}", json={
            "style_category_code": "disabled_style",
            "expected_fields": {"style_category_code": "one_click_fold_g"},
        })
        assert disabled.status_code == 400
        assert "款式分类" in disabled.json()["message"]

        invalid_create = await client.post("/products", json={
            "name": "脏值产品",
            "product_category_code": "ghost",
        })
        assert invalid_create.status_code == 400


@pytest.mark.anyio
async def test_product_serialization_keeps_codes_not_labels(classified):
    db, session = classified
    db.add(Product(
        name="分类产品",
        jst_style_code="STYLE-CLS",
        product_category_code="bathtub",
        style_category_code="one_click_fold_g",
    ))
    db.commit()
    product = db.scalars(select(Product)).one()
    assert product.product_category_code == "bathtub"
    assert product.style_category_code == "one_click_fold_g"


@pytest.mark.anyio
async def test_bulk_classification_is_atomic_and_preserves_untouched_style(classified):
    db, session = classified
    first = Product(name="甲", style_category_code="one_click_fold_g")
    second = Product(name="乙")
    db.add_all([first, second])
    db.commit()
    app = _api(session)
    url = "/products/classification/batch"
    payload = {"products": [{"id": p.id, "product_category_code": None,
                             "style_category_code": p.style_category_code} for p in (first, second)],
               "product_category_code": "bathtub"}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        payload["products"][1]["product_category_code"] = "stale"
        assert (await client.post(url, json=payload)).status_code == 409
        assert first.product_category_code is None
        payload["products"][1]["product_category_code"] = None
        assert (await client.post(url, json={**payload, "style_category_code": "disabled_style"})).status_code >= 400
        assert (await client.post(url, json=payload)).json()["data"]["updated"] == 2
        assert first.style_category_code == "one_click_fold_g" and second.style_category_code is None
        assert (await client.post(url, json=payload)).json()["data"]["updated"] == 0
        app.dependency_overrides[get_current_user] = lambda: make_user(2, roles=(), permissions={"product:view"})
        assert (await client.post(url, json=payload)).status_code == 200
        app.dependency_overrides[get_current_user] = lambda: make_user(3, roles=(), permissions=set())
        assert (await client.post(url, json=payload)).status_code == 403


@pytest.mark.anyio
async def test_new_style_only_classified_when_unambiguous(classified):
    from app.modules.product.jst_sync import apply_records
    from test_jst_product_sync import record
    db, session = classified
    db.add(DictionaryItem(type='product_category', code='folding_bath', label='折叠浴桶'))
    db.commit()
    await apply_records(session, [record(1, name='七巧浴桶'), record(2, name='泡脚桶')])
    await session.commit()
    p = db.scalars(select(Product)).one()
    assert p.product_category_code == 'folding_bath'
    p.product_category_code = 'bathtub'
    db.commit()
    await apply_records(session, [record(1, name='七巧浴桶'), record(3, i_id='B', name='泡脚桶'),
                                  record(4, i_id='B', name='充气泳池'), record(5, i_id='C', name='未知')])
    await session.commit()
    assert p.product_category_code == 'bathtub'
    assert all(not x.product_category_code for x in db.scalars(select(Product).where(Product.id != p.id)))


@pytest.mark.anyio
async def test_new_style_pending_and_manual_clear(classified):
    from app.modules.product.jst_sync import apply_records
    from app.modules.product.service import build_product_stmt, build_sku_overview_stmt
    from app.modules.product.field_overrides import mark_manual_override
    from test_jst_product_sync import record
    db, session = classified
    db.add(DictionaryItem(type='product_category', code='folding_bath', label='折叠浴桶'))
    db.commit()
    await apply_records(session, [
        record(1, name='一键折叠浴桶【G版】绿色+充气泵'),
        record(2, name='折叠浴桶【圆形G版】蓝色'),
        record(3, i_id='B', name='泡脚桶'),
        record(4, i_id='C', name='新款待定'),
    ])
    await session.commit()
    p = db.scalars(select(Product).where(Product.jst_style_code == 'STYLE-A')).one()
    assert (p.product_category_code, p.style_category_code) == ('folding_bath', 'one_click_fold_g')
    for builder in (build_product_stmt, build_sku_overview_stmt):
        assert len(db.execute(builder(product_category='__pending__')).all()) == 2
    p.style_category_code = None
    p.product_category_code = 'bathtub'
    for key in ['product_category_code', 'style_category_code']:
        mark_manual_override(p, key, user_id=1)
    db.commit()
    await apply_records(session, [record(1, name='一键折叠浴桶G版'), record(5, name='一键折叠浴桶G版')])
    await session.commit()
    db.refresh(p)
    assert p.product_category_code == 'bathtub' and p.style_category_code is None


def test_style_evidence_and_conflicts():
    from app.modules.product.auto_category import Catalog
    c = Catalog([('product_category', 'outdoor_pool', '户外泳池'),
                 ('product_category', 'folding_bath', '折叠浴桶'),
                 ('product_style_category', 'square', '方形充气水池'),
                 ('product_style_category', 'free', '免充气方形水池'),
                 ('product_style_category', 'cover', '浴桶收纳袋')],
                [('outdoor_pool', 'square', '泳池套装一', '12345A', 'img')])
    def match(name, code='ABCDE', image=None):
        return c.match(dict(name=name, code=code, image=image))
    assert match('免充气水池【方形】') == ('outdoor_pool', 'free')
    assert match('收纳袋【内置泵】空气浴桶') == ('accessories', 'cover')
    assert match('新产品', image='img') == (None, None)
    assert match('新产品', '12345B', 'img') == ('outdoor_pool', 'square')
    assert match('折叠浴桶', '12345B', 'img') == (None, None)
