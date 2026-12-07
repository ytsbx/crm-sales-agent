"""报价 SKU 模糊搜索：名称/编码/规格都能命中，并带图和建议价。"""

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
from app.modules.pricing.model import ProductCost
from app.modules.pricing.router import router as pricing_router
from app.modules.product.model import Product, Sku


def _session() -> SyncSessionAsAsync:
    engine = make_engine()
    Base.metadata.create_all(
        engine,
        tables=[Product.__table__, Sku.__table__, ProductCost.__table__],
    )
    return SyncSessionAsAsync(Session(engine))


async def _add_fixture(session) -> int:
    product = Product(
        name="折叠浴桶",
        jst_style_code="320",
        source_image_url="https://img.example/product-320.jpg",
    )
    session.add(product)
    await session.flush()
    sku = Sku(
        product_id=product.id,
        sku_code="N00102",
        name="灰白坐姿椅",
        specification="100×55×65",
        source_image_url="https://img.example/n00102.jpg",
        status="active",
    )
    session.add(sku)
    await session.flush()
    session.add(ProductCost(
        sku_id=sku.id,
        factory_cost=Decimal("77.9"),
        sale_price=Decimal("93.48"),
        cost_complete=True,
        currency="CNY",
        effective_from=date(2026, 1, 1),
    ))
    await session.flush()
    return sku.id


def _client(session, *, permissions=("product:view",)):
    app = FastAPI(default_response_class=DecimalJSONResponse)
    app.include_router(pricing_router)
    register_exception_handlers(app)
    app.dependency_overrides[get_db] = lambda: session
    app.dependency_overrides[get_current_user] = lambda: make_user(
        101, roles=("salesperson",), permissions=permissions
    )
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


@pytest.mark.anyio
async def test_search_by_code_returns_image_and_sale_price():
    session = _session()
    sku_id = await _add_fixture(session)
    async with _client(session) as client:
        response = await client.get("/pricing/sku-search", params={"keyword": "N00102"})
        assert response.status_code == 200, response.text
        rows = response.json()["data"]

    assert len(rows) == 1
    row = rows[0]
    assert row["id"] == sku_id
    assert row["sku_code"] == "N00102"
    assert row["image_url"] == "https://img.example/n00102.jpg"
    assert Decimal(str(row["sale_price"])) == Decimal("93.48")
    assert row["price_status"] == "ok"


@pytest.mark.anyio
async def test_search_by_name_and_spec_is_fuzzy():
    session = _session()
    await _add_fixture(session)
    async with _client(session) as client:
        by_name = await client.get("/pricing/sku-search", params={"keyword": "坐姿椅"})
        by_spec = await client.get("/pricing/sku-search", params={"keyword": "55×65"})
        by_style = await client.get("/pricing/sku-search", params={"keyword": "320"})

    assert by_name.status_code == 200, by_name.text
    assert by_spec.status_code == 200, by_spec.text
    assert by_style.status_code == 200, by_style.text
    assert by_name.json()["data"][0]["sku_code"] == "N00102"
    assert by_spec.json()["data"][0]["sku_code"] == "N00102"
    assert by_style.json()["data"][0]["sku_code"] == "N00102"


@pytest.mark.anyio
async def test_search_requires_product_view():
    session = _session()
    await _add_fixture(session)
    async with _client(session, permissions=()) as client:
        response = await client.get("/pricing/sku-search", params={"keyword": "N00102"})
    assert response.status_code == 403
