import pytest
from app.modules.quote import router
from app.modules.quote.schema import QuoteVersionUpdate, QuoteCreate
from test_batch7_cost_lifecycle import case, REQUEST, USER
from test_quote_invoice import setup


@pytest.mark.anyio
async def test_distribution_flag_only_changes_when_requested(case):
    db, session, quote, version, item = await setup(case)
    assert QuoteCreate().distribution_pricing is False
    assert not version.distribution_pricing
    for enabled in (True, False):
        result = await router.update_version(version.id, QuoteVersionUpdate(
            distribution_pricing=enabled), REQUEST, USER, session)
        assert result['data']['distribution_pricing'] is enabled
        await router.update_version(version.id, QuoteVersionUpdate(remark='说明'), REQUEST, USER, session)
        db.refresh(version)
        assert version.distribution_pricing is enabled


@pytest.mark.anyio
async def test_distribution_freight_guard_and_internal_cost(case):
    from decimal import Decimal
    from app.core.errors import AppError
    from app.modules.quote import service
    from app.modules.quote.schema import QuoteChargeInput, QuoteChargeUpdate

    db, session, _, v, item = await setup(case)
    freight, = await service.version_charges(session, v.id)
    freight.amount = Decimal(60)
    await session.flush()
    enable = QuoteVersionUpdate(distribution_pricing=True)
    with pytest.raises(AppError, match="分销单价"):
        await router.update_version(v.id, enable, REQUEST, USER, session)
    db.delete(freight)
    await session.flush()
    await router.update_version(v.id, enable, REQUEST, USER, session)
    assert v.delivery_terms == service.DISTRIBUTION_TERMS
    await service.ensure_freight_confirmed(session, version_id=v.id)
    with pytest.raises(AppError, match="分销单价"):
        await router.add_charge(v.id, QuoteChargeInput(charge_type="logistics", amount=60,
                                freight_payer="customer"), REQUEST, USER, session)
    await router.add_charge(v.id, QuoteChargeInput(charge_type="logistics", amount=0,
                            freight_payer="company", company_freight=60), REQUEST, USER, session)
    assert v.total_amount == v.subtotal_amount and v.logistics_amount == 0
    charge, = await service.version_charges(session, v.id)
    assert charge.company_freight == 60
    with pytest.raises(AppError, match="分销单价"):
        await router.update_charge(charge.id, QuoteChargeUpdate(amount=60, freight_payer="customer"),
                                   REQUEST, USER, session)


@pytest.mark.anyio
async def test_distribution_price_cannot_be_replaced_by_offline_price(case):
    from app.core.errors import AppError
    from app.modules.quote import service
    db, session, quote, v, item = await setup(case)
    v.distribution_pricing = True
    item.price_source = 'customer_specific'
    await session.flush()
    assert not (await service.price_drift(session, version=v))['any_drift']
    assert await service.refresh_prices(session, version=v, user=USER) == {'refreshed': 0, 'skipped': 1}
    with pytest.raises(AppError, match='含基础运费'):
        await service.build_item_snapshot(session, version=v, sku_id=item.sku_id, quantity=1,
            customer_id=quote.customer_id, quoted_price=None, logistics_cost=None,
            opportunity_item_id=None, spec_snapshot=None, remark=None, role_codes=USER.roles)
