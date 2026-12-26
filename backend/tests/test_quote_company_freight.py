"""公司预计运费只影响内部整单利润。"""
from decimal import Decimal as D

import pytest
from pydantic import ValidationError
from sqlalchemy import select

from app.core.errors import AppError
from app.modules.bizdoc.service import build_quote_doc
from app.modules.quote import router, service
from app.modules.quote.model import QuoteCharge, QuoteVersion
from app.modules.quote.schema import QuoteChargeInput, QuoteChargeUpdate
from test_batch7_cost_lifecycle import case, REQUEST, USER, NOW
from test_quote_invoice import setup, invoice


@pytest.mark.anyio
async def test_internal_freight_profit_and_switch(case):
    db, session, quote, version, item = await setup(case)
    from app.modules.order.jst_order_store import JstOrder
    JstOrder.__table__.create(db.get_bind(), checkfirst=True)
    charge = db.scalar(select(QuoteCharge))
    assert charge.company_freight is None
    version.delivery_terms = service.settings_service.DEFAULT_DELIVERY_TERMS
    await invoice(db, session, version)
    for fee in ('12.30', '0', '950.01', '50.25'):
        payload = QuoteChargeUpdate(amount=0, freight_payer='company', company_freight=fee)
        await router.update_charge(charge.id, payload, REQUEST, USER, session)
        detail = (await router.get_version(version.id, USER, session))['data']
        assert D(str(detail['version']['total_profit'])) == D(900) - D(fee)
        assert detail["freight_info"]["company_estimate"] == format(D(fee), ".2f")
        assert item.profit_snapshot == 90 and version.total_amount == 1080
        assert version.invoice_tax_amount == 80 and version.logistics_amount == 0
        assert service.serialize_charge(charge, internal=True)['company_freight'] == format(D(fee), '.2f')
        assert 'company_freight' not in service.serialize_charge(charge)
    assert version.delivery_terms == service.COMPANY_DELIVERY_TERMS
    doc = await build_quote_doc(session, version.id)
    assert 'company_freight' not in str(doc) and '50.25' not in str(doc['charges'])
    copy = QuoteVersion(quote_id=quote.id, version_no=2, created_at=NOW, currency='CNY')
    db.add(copy)
    db.flush()
    await service.copy_version_charges(session, source_id=version.id, target_version=copy)
    db.flush()
    other = db.scalar(select(QuoteCharge).where(QuoteCharge.quote_version_id == copy.id,
                                                 QuoteCharge.charge_type == 'logistics'))
    assert other.company_freight == D('50.25')
    await router.update_charge(charge.id, QuoteChargeUpdate(amount=30, freight_payer='customer'),
                               REQUEST, USER, session)
    assert version.delivery_terms == service.settings_service.DEFAULT_DELIVERY_TERMS
    assert charge.company_freight is None and version.total_amount == 1110
    assert (await router.get_version(version.id, USER, session))['data']['version']['total_profit'] == 900


def test_no_double_charge():
    with pytest.raises(AppError):
        service.mark_logistics_confirmed(QuoteCharge(charge_type='logistics', amount=D(25),
                                                     freight_payer='company', company_freight=D(25)))
    for value in ('-1', '0.001', 'NaN'):
        with pytest.raises(ValidationError):
            QuoteChargeInput(charge_type='logistics', amount=0, freight_payer='company', company_freight=value)


def test_freight_guide_distinguishes_missing_unconfirmed_and_zero():
    reason = service.quote_freight_unconfirmed_reason
    assert reason([]) is None
    charge = QuoteCharge(charge_type='logistics', freight_payer='company',
                         description='金华至宁波', amount=D(0), company_freight=D(0))
    assert '金华至宁波' in reason([charge])
    assert '客户承担' not in reason([charge])
    charge.logistics_confirmed_at = NOW
    assert reason([charge]) is None
    assert reason([], QuoteVersion(distribution_pricing=True)) is None


@pytest.mark.anyio
@pytest.mark.parametrize('over_limit', [False, True])
async def test_price_gate_does_not_depend_on_a_freight_entry(case, over_limit):
    from test_batch7_cost_lifecycle import build, submit

    raw, session, quote, version = case
    raw.query(QuoteCharge).delete()
    item = await build(raw, session, version, cost='complete')
    if over_limit:
        item.minimum_price_snapshot = D(120)
    raw.flush()
    instance, required = await submit(session, quote, version)
    assert required is over_limit
    assert (instance is not None) is over_limit
    assert version.approval_status == ('pending' if over_limit else 'approved')
    assert version.total_amount == D(100)
    assert version.sent_at is None and version.accepted_at is None
    assert raw.query(QuoteCharge).count() == 0
    assert service.internal_freight_info([])['payer'] == '未填写'
    if not over_limit:
        await service.ensure_version_pdf_exportable(session, version)


def test_order_freight_requires_explicit_amount_and_confirmation():
    reason = service.order_freight_reason
    other = QuoteCharge(charge_type="other", description="运费", amount=D(6))
    assert reason([other])
    charge = QuoteCharge(charge_type="logistics", amount=D(8))
    assert reason([charge])
    charge.logistics_confirmed_at = NOW
    assert reason([charge]) is None  # 已确认的历史正数代收
    charge.freight_payer, charge.amount = "customer", D(0)
    assert reason([charge])
    charge.freight_payer = "company"
    assert reason([charge])
    charge.company_freight = D(0)
    assert reason([charge]) is None
    charge.logistics_confirmed_at = None
    assert reason([charge])
