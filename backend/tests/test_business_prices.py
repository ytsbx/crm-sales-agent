"""业务端只看两个价格：出厂价（聚水潭 cost_price）和建议零售价（sale_price）。

四项成本明细、标准价、最低保护价都不在这个接口里。
"""

from datetime import date
from decimal import Decimal

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy.orm import Session

from conftest import SyncSessionAsAsync, make_engine, make_user

from app.core.base import Base
from app.core.database import get_db
from app.core.deps import get_current_user
from app.core.errors import register_exception_handlers
from app.core.jsonio import DecimalJSONResponse
from app.modules.pricing.model import PriceRule, ProductCost
from app.modules.pricing.router import router as pricing_router
from app.modules.product.model import Product, Sku


def _session() -> SyncSessionAsAsync:
    engine = make_engine()
    Base.metadata.create_all(
        engine,
        tables=[Product.__table__, Sku.__table__, ProductCost.__table__, PriceRule.__table__],
    )
    return SyncSessionAsAsync(Session(engine))


async def _add_fixture(session) -> int:
    product = Product(name="业务价格测试款")
    session.add(product)
    await session.flush()
    sku = Sku(product_id=product.id, sku_code="BIZ-1", name="业务价格测试 SKU")
    session.add(sku)
    await session.flush()
    session.add(ProductCost(
        sku_id=sku.id,
        factory_cost=Decimal("100"),
        sale_price=Decimal("199"),
        cost_complete=True,
        currency="CNY",
        effective_from=date(2026, 1, 1),
    ))
    session.add(PriceRule(
        sku_id=sku.id,
        customer_level=None,
        min_qty=Decimal("0"),
        minimum_price=Decimal("150"),
        currency="CNY",
        status="active",
    ))
    await session.flush()
    return sku.id


def _client(session, *, permissions):
    app = FastAPI(default_response_class=DecimalJSONResponse)
    app.include_router(pricing_router)
    register_exception_handlers(app)
    app.dependency_overrides[get_db] = lambda: session
    app.dependency_overrides[get_current_user] = lambda: make_user(
        101, roles=("salesperson",), permissions=permissions
    )
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


@pytest.mark.anyio
async def test_pricing_sku_options_report_readonly_source_price():
    session = _session()
    local_sku_id = await _add_fixture(session)
    local_sku = await session.get(Sku, local_sku_id)
    session.add(Sku(product_id=local_sku.product_id, sku_code="JST-SKU", jst_id="source"))
    session.add(Sku(product_id=local_sku.product_id, sku_code="JST-BUNDLE", jst_bundle_code="bundle"))
    await session.flush()

    async with _client(session, permissions=("product:view", "price:manage")) as client:
        response = await client.get("/pricing/sku-options")
    assert response.status_code == 200, response.text
    flags = {row["sku_code"]: row["source_price_readonly"] for row in response.json()["data"]}
    assert flags == {"BIZ-1": False, "JST-SKU": True, "JST-BUNDLE": True}


@pytest.mark.anyio
async def test_business_prices_only_exposes_two_prices():
    session = _session()
    sku_id = await _add_fixture(session)
    async with _client(session, permissions=("product:view",)) as client:
        response = await client.get(f"/skus/{sku_id}/business-prices")
        assert response.status_code == 200, response.text
        data = response.json()["data"]

    assert Decimal(str(data["factory_price"])) == Decimal("199")
    assert data["factory_price_complete"] is True
    assert data["factory_price_currency"] == "CNY"
    assert Decimal(str(data["suggested_retail_price"])) == Decimal("199")
    assert data["suggested_retail_price_currency"] == "CNY"
    # 兼容字段 factory_price 只承载基本售价；成本依照权限继续隐藏。
    assert data["cost_price"] is None and data["cost_price_visible"] is False
    for forbidden in (
        "purchase_cost",
        "production_cost",
        "package_cost",
        "processing_cost",
        "standard_price",
        "minimum_price",
    ):
        assert forbidden not in data


@pytest.mark.anyio
async def test_business_prices_requires_product_view_and_reports_incomplete_cost():
    session = _session()
    sku_id = await _add_fixture(session)
    async with _client(session, permissions=()) as client:
        assert (await client.get(f"/skus/{sku_id}/business-prices")).status_code == 403

        # 管理员虽然能进成本页，但业务价格接口同样只返回两个数。
        async with _client(session, permissions=("product:view", "price:manage")) as admin:
            response = await admin.get(f"/skus/{sku_id}/business-prices")
            assert response.status_code == 200
            assert "purchase_cost" not in response.json()["data"]

    cost = session._session.query(ProductCost).one()
    # 2026-12-12 口径对齐后：factory_price 装的是出厂价（聚水潭 sale_price），
    # 完整性也只看 sale_price；成本价走 cost_price 字段，且只对 price:manage 下发。
    cost.sale_price = None
    cost.factory_cost = None
    cost.cost_complete = False
    await session.commit()
    async with _client(session, permissions=("product:view",)) as client:
        data = (await client.get(f"/skus/{sku_id}/business-prices")).json()["data"]
    assert data["factory_price_complete"] is False
    # 没有 price:manage：成本价连值都不给。
    assert data["cost_price"] is None
    assert data["cost_price_visible"] is False
