"""订单中心四个独立搜索条件（2026-12-08 主人：输入即查）。

订单号 / 客户名称 / 产品名称 / 型号规格 各自独立、可叠加；
产品与型号要穿过 订单明细 → SKU → 产品，定制件无 SKU 时匹配明细快照。
"""
from decimal import Decimal

import pytest

from app.core.audit import AuditLog
from app.modules.customer.model import Customer
from app.modules.order import router
from app.modules.order.model import SalesOrder, SalesOrderItem
from app.modules.product.model import Product, Sku
from conftest import SyncSessionAsAsync, make_user


@pytest.fixture
def order_search_db(db_session):
    for model in (Product, Sku, SalesOrderItem, AuditLog):
        model.__table__.create(db_session.get_bind(), checkfirst=True)
    db_session.add_all([
        Customer(id=1, name="义乌测试客户", owner_id=101),
        Customer(id=2, name="宁波测试公司", owner_id=101),
        Product(id=1, name="纸盒"),
        Product(id=2, name="彩盒"),
        Sku(id=1, product_id=1, sku_code="3203ZYSG", specification="10x10"),
        Sku(id=2, product_id=2, sku_code="OTHER-1", specification="20x20"),
        SalesOrder(id=1, order_no="SO-2026-0361", customer_id=1, owner_id=101),
        SalesOrder(id=2, order_no="SO-2026-0362", customer_id=2, owner_id=101),
        SalesOrderItem(order_id=1, sku_id=1, quantity=Decimal(1),
                       unit_price=Decimal(1), amount=Decimal(1)),
        SalesOrderItem(order_id=2, sku_id=2, quantity=Decimal(1),
                       unit_price=Decimal(1), amount=Decimal(1)),
        # 定制件：没有 SKU，名称/规格只留在快照里
        SalesOrder(id=3, order_no="SO-2026-0363", customer_id=1, owner_id=101),
        SalesOrderItem(order_id=3, sku_id=None, sku_snapshot="定制彩盒 30x30",
                       specification="30x30", quantity=Decimal(1),
                       unit_price=Decimal(1), amount=Decimal(1)),
    ])
    db_session.commit()
    return db_session


async def _search(db_session, **kwargs):
    user = make_user(101, permissions={"order:view"})
    result = await router.list_orders(
        page=1, page_size=20, user=user,
        session=SyncSessionAsAsync(db_session), **kwargs,
    )
    return result["data"]["total"]


@pytest.mark.anyio
async def test_order_no_filter(order_search_db):
    assert await _search(order_search_db, order_no="0361") == 1
    assert await _search(order_search_db, order_no="SO-2026") == 3


@pytest.mark.anyio
async def test_customer_name_filter(order_search_db):
    assert await _search(order_search_db, customer_name="义乌") == 2
    assert await _search(order_search_db, customer_name="宁波") == 1


@pytest.mark.anyio
async def test_product_name_filter(order_search_db):
    assert await _search(order_search_db, product_name="纸盒") == 1
    # 定制件无 SKU，靠明细快照也要能搜到
    assert await _search(order_search_db, product_name="彩盒") == 2


@pytest.mark.anyio
async def test_model_filter(order_search_db):
    assert await _search(order_search_db, model="3203") == 1
    assert await _search(order_search_db, model="30x30") == 1


@pytest.mark.anyio
async def test_filters_combine(order_search_db):
    assert await _search(order_search_db, order_no="0361", customer_name="义乌") == 1
    assert await _search(order_search_db, order_no="0361", customer_name="宁波") == 0
    assert await _search(order_search_db, product_name="纸盒", model="3203") == 1
    assert await _search(order_search_db, product_name="纸盒", model="20x20") == 0


@pytest.mark.anyio
async def test_blank_filters_ignore(order_search_db):
    assert await _search(order_search_db, order_no="  ", customer_name="",
                         product_name="", model="") == 3