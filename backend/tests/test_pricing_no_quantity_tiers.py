from decimal import Decimal as D
import pytest
from pydantic import ValidationError
from test_batch7_cost_lifecycle import case
from app.core.errors import AppError
from app.modules.pricing import service
from app.modules.pricing.model import CustomerPriceRule, PriceRule
from app.modules.pricing.schema import PriceRuleCreate, PriceRuleUpdate, CustomerPriceCreate, CustomerPriceUpdate


@pytest.mark.parametrize('model,base', [
    (PriceRuleCreate, {'sku_id': 1}), (PriceRuleUpdate, {}),
    (CustomerPriceCreate, {'customer_id': 1, 'sku_id': 1, 'agreed_price': '8'}), (CustomerPriceUpdate, {}),
])
@pytest.mark.parametrize('tier', [{'min_qty': 10}, {'max_qty': 100}])
def test_api_rejects_quantity_tiers(model, base, tier):
    with pytest.raises(ValidationError, match='数量分档已停用'):
        model(**base, **tier)


@pytest.mark.anyio
async def test_quantity_does_not_select_price_or_protection(case):
    raw, session, _, _ = case
    raw.add(PriceRule(sku_id=1, min_qty=D(100), max_qty=D(200), minimum_price=D(9), status='active'))
    raw.add(CustomerPriceRule(customer_id=1, sku_id=1, min_qty=D(100), max_qty=D(200), agreed_price=D(8), status='active'))
    raw.flush()
    for qty in [D(1), D(150), D(999)]:
        assert (await service.find_price_rule(session, sku_id=1, quantity=qty, customer_level=None)).minimum_price == D(9)
        assert (await service.find_customer_price(session, customer_id=1, sku_id=1, quantity=qty)).agreed_price == D(8)


@pytest.mark.anyio
async def test_conflicting_old_tiers_fail_instead_of_picking_one(case):
    raw, session, _, _ = case
    for low, high, price in [(0, 99, 9), (100, 200, 8)]:
        raw.add(PriceRule(sku_id=1, min_qty=D(low), max_qty=D(high), minimum_price=D(price), status='active'))
        raw.add(CustomerPriceRule(customer_id=1, sku_id=1, min_qty=D(low), max_qty=D(high), agreed_price=D(price), status='active'))
    raw.flush()
    with pytest.raises(AppError, match='冲突'):
        await service.find_customer_price(session, customer_id=1, sku_id=1, quantity=D(1))
    with pytest.raises(AppError, match='冲突'):
        await service.find_price_rule(session, sku_id=1, quantity=D(1), customer_level=None)
    assert await service.find_price_rule_conflict(session, sku_id=1, customer_level=None, min_qty=D(999), max_qty=None, effective_from=None, effective_to=None)
    assert await service.find_customer_price_conflict(session, customer_id=1, sku_id=1, min_qty=D(999), max_qty=None, effective_from=None, effective_to=None)
