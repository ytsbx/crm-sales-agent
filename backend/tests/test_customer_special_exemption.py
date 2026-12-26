from datetime import date, timedelta
from decimal import Decimal as D
import pytest

from test_batch7_cost_lifecycle import case, USER
from app.modules.pricing import service as pricing
from app.modules.pricing.model import CustomerPriceRule, PriceRule, ProductCost
from app.modules.quote import service as quotes
from app.modules.quote.model import QuoteCharge
from app.modules.settings.model import SystemSetting
from app.core.errors import AppError
from app.modules.product.model import Sku


def seed(raw, **overrides):
    raw.add(ProductCost(sku_id=1, effective_from=date(2020, 1, 1), factory_cost=D(9), sale_price=D(15), cost_complete=True))
    raw.add(PriceRule(sku_id=1, min_qty=D(0), minimum_price=D(12), status='active'))
    values = dict(customer_id=1, sku_id=1, agreed_price=D(10), min_qty=D(0), status='active')
    values.update(overrides)
    raw.add(CustomerPriceRule(**values))
    raw.flush()


@pytest.mark.anyio
@pytest.mark.parametrize('price,exempt', [('10', True), ('9.99', False), ('10.01', True)])
async def test_at_or_above_agreed_price_exempt(case, price, exempt):
    raw, session, _, _ = case
    seed(raw)
    result = await pricing.calculate_price(session, sku_id=1, quantity=D(1), customer_id=1, quoted_price=D(price), role_codes=USER.roles)
    assert result['special_price_exempt'] is exempt
    assert result['approval_required'] is (not exempt)


@pytest.mark.anyio
@pytest.mark.parametrize('overrides', [{'status': 'historical'}, {'effective_to': date.today()-timedelta(days=1)}, {'effective_from': date.today()+timedelta(days=1)}])
async def test_inapplicable_special_price_not_exempt(case, overrides):
    raw, session, _, _ = case
    seed(raw, **overrides)
    result = await pricing.calculate_price(session, sku_id=1, quantity=D(1), customer_id=1, quoted_price=D(10), role_codes=USER.roles)
    assert result['special_price_exempt'] is False
    assert result['approval_required'] is True


@pytest.mark.anyio
@pytest.mark.parametrize('quoted', ['10', '10.5'])
async def test_submit_does_not_reintroduce_margin_or_protection_approval(case, quoted):
    raw, session, quote, version = case
    seed(raw)
    item = await quotes.build_item_snapshot(session, version=version, sku_id=1, quantity=D(1), customer_id=1, quoted_price=D(quoted), logistics_cost=D(0), opportunity_item_id=None, spec_snapshot=None, remark=None, role_codes=USER.roles)
    raw.add(item)
    raw.flush()
    await quotes.recalc_version(session, version)
    _, required = await quotes.submit_for_approval(session, quote=quote, version=version, applicant_id=1, user_roles=USER.roles)
    assert required is False
    assert item.approval_required is False


@pytest.mark.anyio
async def test_special_price_does_not_override_hard_floor(case):
    raw, session, quote, version = case
    seed(raw, agreed_price=D(8))
    raw.add(SystemSetting(key='hard_floor', value={'mode': 'cost'}))
    raw.flush()
    result = await pricing.calculate_price(session, sku_id=1, quantity=D(1), customer_id=1, quoted_price=D(8), role_codes=USER.roles)
    assert result['approval_required'] is False
    assert result['approval_triggers']['below_hard_floor'] is True
    item = await quotes.build_item_snapshot(session, version=version, sku_id=1, quantity=D(1), customer_id=1, quoted_price=D(8), logistics_cost=D(0), opportunity_item_id=None, spec_snapshot=None, remark=None, role_codes=USER.roles)
    raw.add(item)
    raw.flush()
    await quotes.recalc_version(session, version)
    with pytest.raises(AppError, match='绝对底价'):
        await quotes.submit_for_approval(session, quote=quote, version=version, applicant_id=1, user_roles=USER.roles)


@pytest.mark.anyio
async def test_additional_order_discount_requires_normal_approval(case):
    raw, session, quote, version = case
    seed(raw)
    item = await quotes.build_item_snapshot(session, version=version, sku_id=1, quantity=D(1), customer_id=1, quoted_price=D(10), logistics_cost=D(0), opportunity_item_id=None, spec_snapshot=None, remark=None, role_codes=USER.roles)
    raw.add(item)
    raw.add(QuoteCharge(quote_version_id=1, charge_type='other', description='额外优惠', amount=D(-1), is_discount=True))
    raw.flush()
    await quotes.recalc_version(session, version)
    _, required = await quotes.submit_for_approval(session, quote=quote, version=version, applicant_id=1, user_roles=USER.roles)
    assert required is True


@pytest.mark.anyio
@pytest.mark.parametrize('regular_price,expected', [('20', False), ('10', True)])
async def test_mixed_order_special_line_does_not_bypass_regular_line(case, regular_price, expected):
    raw, session, quote, version = case
    seed(raw)
    raw.add(Sku(id=2, product_id=1, sku_code='REGULAR', name='普通商品'))
    raw.add(ProductCost(sku_id=2, effective_from=date(2020, 1, 1), factory_cost=D(9), sale_price=D(15), cost_complete=True))
    raw.add(PriceRule(sku_id=2, min_qty=D(0), minimum_price=D(12), status='active'))
    raw.flush()
    for sku_id, price in [(1, '10'), (2, regular_price)]:
        item = await quotes.build_item_snapshot(session, version=version, sku_id=sku_id, quantity=D(1), customer_id=1, quoted_price=D(price), logistics_cost=D(0), opportunity_item_id=None, spec_snapshot=None, remark=None, role_codes=USER.roles)
        raw.add(item)
    raw.flush()
    await quotes.recalc_version(session, version)
    _, required = await quotes.submit_for_approval(session, quote=quote, version=version, applicant_id=1, user_roles=USER.roles)
    assert required is expected

@pytest.mark.anyio
async def test_tax_inclusive_mixed_order_does_not_multiply_special_price_rounding(case):
    """约定价行的单价拆税舍入差不能摊给普通商品，影响折扣、毛利或保护价。"""
    from app.modules.pricing.model import PricePermission
    from app.modules.user.model import Role

    raw, session, quote, version = case
    roles = ['mixed_tax_sales']
    raw.add_all([
        Role(id=44, code=roles[0], name='含税混单测试'),
        PricePermission(role_id=44, minimum_margin=D(0), discount_limit=D('0.10')),
        Sku(id=2, product_id=1, sku_code='REGULAR', name='普通商品'),
        ProductCost(sku_id=1, effective_from=date(2020, 1, 1), factory_cost=D('0.85'),
                    sale_price=D('1.20'), cost_complete=True),
        ProductCost(sku_id=2, effective_from=date(2020, 1, 1), factory_cost=D(10),
                    sale_price=D('11.11'), cost_complete=True),
        CustomerPriceRule(customer_id=1, sku_id=1, agreed_price=D('0.90'), min_qty=D(0), status='active'),
    ])
    version.invoice_type = 'special'
    version.invoice_tax_rate = D(13)
    version.price_includes_tax = True
    raw.flush()
    items = []
    for sku_id, quantity, price in [(1, 10000, '1.02'), (2, 1, '11.30')]:
        item = await quotes.build_item_snapshot(
            session, version=version, sku_id=sku_id, quantity=D(quantity), customer_id=1,
            quoted_price=D(price), logistics_cost=D(0), opportunity_item_id=None,
            spec_snapshot=None, remark=None, role_codes=roles,
        )
        raw.add(item)
        items.append(item)
    raw.flush()
    await quotes.recalc_version(session, version)
    raw.flush()
    # 普通商品未税恰好 10 元。先把约定价行拆成 0.9027 再乘一万，会误扣 0.45 元。
    assert version.subtotal_amount - version.invoice_tax_amount == D('9036.55')
    preview = await quotes.assess_quote_prices(
        session, quote=quote, version=version, items=items, user_roles=roles,
    )
    assert not preview.offending
    _, required = await quotes.submit_for_approval(
        session, quote=quote, version=version, applicant_id=1, user_roles=roles,
    )
    assert required is False
    assert version.approval_status == 'approved'
