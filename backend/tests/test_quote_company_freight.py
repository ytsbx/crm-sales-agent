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
