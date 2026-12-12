from decimal import Decimal

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import select

from app.core.database import get_db
from app.core.deps import get_current_user
from app.core.errors import register_exception_handlers
from app.core.jsonio import DecimalJSONResponse
from app.modules.product.model import Product, Sku
from app.modules.product.schema import SkuCreate, SkuUpdate, SkuStandaloneCreate
from app.modules.product.router import router as product_router
from app.modules.pricing.router import router as pricing_router
from app.modules.pricing.schema import SkuPackingCostUpdate
from conftest import make_user
from test_jst_product_sync import catalog, record
from app.modules.product import jst_sync


@pytest.mark.parametrize('schema', [SkuCreate, SkuUpdate, SkuStandaloneCreate])
@pytest.mark.parametrize('value', [None, '0', '12.34'])
def test_product_write_rejects_financial_field(schema, value):
    with pytest.raises(ValueError, match='价格中心'):
        schema.model_validate({'product_id': 1, 'carton_extra_labor_cost': value})


@pytest.mark.parametrize('value', ['-1', '1.001', 'NaN', 'Infinity', '10000000000', 'x'])
def test_cost_rejects_invalid_amounts(value):
    with pytest.raises(ValueError):
        SkuPackingCostUpdate.model_validate({'carton_extra_labor_cost': value, 'expected_cost': None})


def test_cost_requires_edit_baseline_and_explicit_value():
    for data in ({'carton_extra_labor_cost': '1'}, {'expected_cost': None}):
        with pytest.raises(ValueError):
            SkuPackingCostUpdate.model_validate(data)


@pytest.mark.anyio
async def test_cost_permission_preservation_exactness_and_conflict(catalog):
    db, session = catalog
    await jst_sync.apply_records(session, [record()])
    sku = db.scalars(select(Sku)).one()
    sku.weight = Decimal('1.234')
    sku.carton_extra_labor_cost = Decimal('12.34')
    await session.commit()
    app = FastAPI(default_response_class=DecimalJSONResponse)
    app.include_router(product_router)
    app.include_router(pricing_router)
    register_exception_handlers(app)
    app.dependency_overrides[get_db] = lambda: session
    def permissions(*values):
        app.dependency_overrides[get_current_user] = lambda: make_user(
            101, roles=('salesperson',), permissions=values)
    path = f'/skus/{sku.id}/packing-cost'
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
        permissions('product:view', 'product:manage')
        assert (await client.get(path)).status_code == 403
        assert (await client.patch(path, json={'carton_extra_labor_cost': '1', 'expected_cost': '12.34'})).status_code == 403
        assert (await client.patch(f'/skus/{sku.id}', json={'carton_extra_labor_cost': '1'})).status_code == 400
        sku_path = f'/skus/{sku.id}'
        assert (await client.patch(sku_path, json={'weight': '2.345'})).status_code == 409
        assert sku.weight == Decimal('1.234')
        response = await client.patch(sku_path, json={'weight': '1.234'})
        assert response.status_code == 200
        assert 'carton_extra_labor_cost' not in response.json()['data']
        assert 'carton_extra_labor_cost_exact' not in response.json()['data']
        assert sku.carton_extra_labor_cost == Decimal('12.34')
        permissions('price:manage')
        assert (await client.get(path)).json()['data']['carton_extra_labor_cost'] == '12.34'
        # 未维护、明确0、最大金额均完整往返，不能浮点化，也不能遗漏基线。
        for old, value in [('12.34', '9999999999.99'), ('9999999999.99', '0'), ('0', None), (None, '1.23')]:
            response = await client.patch(path, json={'carton_extra_labor_cost': value, 'expected_cost': old})
            assert response.status_code == 200, response.text
            assert response.json()['data']['carton_extra_labor_cost'] == value
            assert sku.weight == Decimal('1.234')
        stale = await client.patch(path, json={'carton_extra_labor_cost': '9', 'expected_cost': None})
        assert stale.status_code == 409
        assert sku.carton_extra_labor_cost == Decimal('1.23')
        from app.core.audit import AuditLog
        log = db.scalars(select(AuditLog).where(AuditLog.business_type == 'product_cost').order_by(AuditLog.id.desc())).first()
        assert log.business_id is None and log.after_data['sku_id'] == sku.id
        assert log.after_data['carton_extra_labor_cost'] == '1.23'
        product = db.get(Product, sku.product_id)
        from datetime import datetime, UTC
        product.deleted_at = datetime.now(UTC)
        await session.commit()
        assert (await client.get(path)).status_code == 404
        assert (await client.patch(path, json={'carton_extra_labor_cost': '2', 'expected_cost': '1.23'})).status_code == 404
