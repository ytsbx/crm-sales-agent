"""显示层 # 清洗的搜索配套（2026-12-08 主人拍板）。

库里原名保留聚水潭的「80#」「#70」，显示层换成「80号」「70号」；
搜索必须两种打法都认：打 80# 命中原文，打 80号 命中 replace 后的名字。
"""
import pytest

from app.modules.product import router
from app.modules.pricing.model import ProductCost
from app.modules.product.model import Product, Sku
from app.modules.product.model import SkuWarehouseStock
from app.modules.product.service import build_product_stmt
from conftest import SyncSessionAsAsync, make_user


@pytest.fixture
def hash_name_db(db_session):
    for model in (Product, Sku, ProductCost, SkuWarehouseStock):
        model.__table__.create(db_session.get_bind(), checkfirst=True)
    db_session.add_all([
        Product(id=1, name="七巧浴桶【常规—棉条款】"),
        Sku(id=1, product_id=1, sku_code="3203ZYSG",
            name="七巧浴桶【常规—棉条款】80#紫悦舒眠"),
        Sku(id=2, product_id=1, sku_code="BG-70",
            name="【普通保温盖#70】"),
    ])
    db_session.commit()
    return db_session


def _product_ids(session, keyword):
    stmt = build_product_stmt(keyword=keyword)
    return [row.id for row in session.execute(stmt).scalars().all()]


def test_product_search_accepts_both_hash_and_hao(hash_name_db):
    assert _product_ids(hash_name_db, "80#") == [1]
    assert _product_ids(hash_name_db, "80号") == [1]
    assert _product_ids(hash_name_db, "保温盖#70") == [1]
    assert _product_ids(hash_name_db, "保温盖70号") == [1]
    assert _product_ids(hash_name_db, "不存在的词") == []


@pytest.mark.anyio
async def test_sku_list_search_accepts_hao(hash_name_db):
    user = make_user(101, permissions={"product:view"})
    result = await router.list_skus(
        keyword="80号", product_id=None, status="active", page=1, page_size=20,
        _=user, session=SyncSessionAsAsync(hash_name_db),
    )
    codes = [item["sku_code"] for item in result["data"]["items"]]
    assert codes == ["3203ZYSG"]
    result2 = await router.list_skus(
        keyword="70号", product_id=None, status="active", page=1, page_size=20,
        _=user, session=SyncSessionAsAsync(hash_name_db),
    )
    assert [item["sku_code"] for item in result2["data"]["items"]] == ["BG-70"]