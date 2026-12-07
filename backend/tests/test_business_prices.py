"""业务端只看两个价格：出厂价（成本合计）和建议零售价（默认规则指导价）。

四项成本明细属于生产 ERP，不能从业务价格接口漏出去；标准价、最低保护价
也不在这个接口里。这里直接打路由，钉住返回白名单和权限。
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
        purchase_cost=Decimal("60"),
        production_cost=Decimal("15"),
        package_cost=Decimal("10"),
        processing_cost=Decimal("15"),
        currency="CNY",
        effective_from=date(2026, 1, 1),
    ))
    session.add(PriceRule(
        sku_id=sku.id,
        customer_level=None,
        min_qty=Decimal("0"),
        guide_price=Decimal("199"),
        standard_price=Decimal("299"),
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
async def test_business_prices_only_exposes_two_prices():
    session = _session()
    sku_id = await _add_fixture(session)
    async with _client(session, permissions=("product:view",)) as client:
        response = await client.get(f"/skus/{sku_id}/business-prices")
        assert response.status_code == 200, response.text
        data = response.json()["data"]

    assert Decimal(str(data["factory_price"])) == Decimal("100")
    assert data["factory_price_complete"] is True
    assert data["factory_price_currency"] == "CNY"
    assert Decimal(str(data["suggested_retail_price"])) == Decimal("199")
    assert data["suggested_retail_price_currency"] == "CNY"
    # 业务端白名单：四项成本明细、标准价、最低保护价都不能出现。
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
    cost.package_cost = None
    await session.commit()
    async with _client(session, permissions=("product:view",)) as client:
        data = (await client.get(f"/skus/{sku_id}/business-prices")).json()["data"]
    assert data["factory_price_complete"] is False
