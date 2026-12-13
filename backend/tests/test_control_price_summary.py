from datetime import timedelta
from decimal import Decimal as D
import pytest
from test_batch7_cost_lifecycle import case
from app.core.timebase import today_business
from app.modules.pricing.model import PriceRule
from app.modules.pricing.service import control_price_summary
from app.modules.pricing.router import get_business_prices
from conftest import make_user


@pytest.mark.anyio
async def test_card_ignores_expired_future_and_disabled_prices(case):
    raw, session, _, _ = case
    today = today_business()
    raw.add_all([
        PriceRule(sku_id=1, minimum_price=D(9), min_qty=0, status='active'),
        PriceRule(sku_id=1, minimum_price=D(5), min_qty=0, status='active', effective_to=today-timedelta(days=1)),
        PriceRule(sku_id=1, minimum_price=D(3), min_qty=0, status='active', effective_from=today+timedelta(days=1)),
        PriceRule(sku_id=1, minimum_price=D(1), min_qty=0, status='disabled'),
    ])
    raw.flush()
    result = await control_price_summary(session, 1)
    assert result['state'] == 'single' and result['price'] == D(9)
    assert len(result['rules']) == 1


@pytest.mark.anyio
async def test_card_does_not_mix_customer_scopes(case):
    raw, session, _, _ = case
    raw.add_all([PriceRule(sku_id=1, minimum_price=D(9), min_qty=0, status='active'), PriceRule(sku_id=1, minimum_price=D(5), min_qty=0, status='active', customer_level='A')])
    raw.flush()
    result = await control_price_summary(session, 1)
    assert result['state'] == 'by_customer' and result['price'] is None
    assert len(result['rules']) == 2


@pytest.mark.anyio
async def test_card_reports_conflicting_rules_instead_of_minimum(case):
    raw, session, _, _ = case
    raw.add_all([PriceRule(sku_id=1, minimum_price=D(value), min_qty=0, status='active') for value in [9, 5]])
    raw.flush()
    result = await control_price_summary(session, 1)
    assert result['state'] == 'conflict' and result['price'] is None


@pytest.mark.anyio
async def test_card_price_rules_respect_existing_price_permission(case):
    raw, session, _, _ = case
    raw.add(PriceRule(sku_id=1, minimum_price=D(9), min_qty=0, status='active'))
    raw.flush()
    public = await get_business_prices(1, make_user(1, permissions=('product:view',)), session)
    assert public['data']['control_price'] == {'state': 'no_permission', 'price': None, 'rules': []}
    manager = await get_business_prices(1, make_user(1, permissions=('product:view', 'price:manage')), session)
    assert manager['data']['control_price']['price'] == D(9)
