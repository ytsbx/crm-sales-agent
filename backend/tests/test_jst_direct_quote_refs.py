"""正式下单回执独立于客户反馈。未核实的订单仍沿用原有匹配条件。"""
from types import SimpleNamespace

import pytest

from app.core.audit import AuditLog
from app.modules.order.jst_order_store import JstOrder, grouped_outbound, import_shipped_orders
from app.modules.order.jst_quotes import linked_orders, list_quote_refs, resolve
from app.modules.quote.jst_order_submit import CANCELLED, REVIEW, VERIFIED
from app.modules.quote.model import Quote, QuoteVersion
from test_jst_quotes import NOW, PAYLOAD, USER, setup_case
from test_shipment_ledger import ledger


RECEIPT = dict(order_id='700', version_id=12, customer_id=31, so_id='CRM-12345678',
               shop_id='1001', freight='10')


async def direct_case(ledger):
    db, session = await setup_case(ledger)
    db.get(Quote, 1).status = 'approved'
    version = db.get(QuoteVersion, 12)
    version.approval_status, version.approved_at, version.accepted_at = 'approved', NOW, None
    db.flush()
    batches = (await session.execute(grouped_outbound([700]))).all()
    return db, session, batches


@pytest.mark.anyio
async def test_verified_order_remains_visible_without_customer_feedback(ledger):
    db, session, batches = await direct_case(ledger)
    db.add(AuditLog(business_type='quote', business_id=1, action=VERIFIED, after_data=RECEIPT))
    db.flush()
    expected = {'700': [dict(quote_id=1, quote_no='Q1', version_id=12, version_no=2)]}
    # 核实成功后即使同步稍晚，列表也能显示报价来源。
    assert await list_quote_refs(session, batches, None) == expected
    await import_shipped_orders(session, [
        dict(PAYLOAD, order_id='700', online_order_no=RECEIPT['so_id'], shop_id='1001', ordered_at=NOW.isoformat())
    ], captured_at=NOW, offline_shop_ids={'1001'})
    db.expire_all()
    assert db.get(JstOrder, 700).quote_version_id == 12
    assert await list_quote_refs(session, batches, None) == expected
    assert await linked_orders(session, 12, USER) == ['700']
    assert (await resolve(session, 700, user=USER))['linked']['version_id'] == 12
    assert not (await list_quote_refs(session, batches, [98])).get('700')
    assert not await linked_orders(session, 12, SimpleNamespace(id=98, data_scope='self'))
    assert db.get(QuoteVersion, 12).accepted_at is None


@pytest.mark.anyio
@pytest.mark.parametrize('change, later', [
    ({'order_id': '701'}, None), ({'version_id': 33}, None), ({'customer_id': 32}, None),
    ({}, REVIEW), ({}, CANCELLED),
])
async def test_mismatched_or_retracted_receipt_does_not_validate_link(ledger, change, later):
    db, session, batches = await direct_case(ledger)
    order = db.get(JstOrder, 700)
    order.quote_version_id, order.quote_customer_id = 12, 31
    db.add(AuditLog(business_type='quote', business_id=1, action=VERIFIED, after_data={**RECEIPT, **change}))
    if later:
        db.add(AuditLog(business_type='quote', business_id=1, action=later, after_data=RECEIPT))
    db.flush()
    assert not (await list_quote_refs(session, batches, None)).get('700')
    assert not await linked_orders(session, 12, USER)


@pytest.mark.anyio
async def test_approved_only_does_not_expand_manual_or_automatic_matching(ledger):
    db, session, batches = await direct_case(ledger)
    assert not (await resolve(session, 700, user=USER))['candidates']
    assert not (await resolve(session, 700, automatic=True))['linked']
    assert not (await resolve(session, 700, user=USER, confirm=12))['linked']
    assert db.get(JstOrder, 700).quote_version_id is None


@pytest.mark.anyio
@pytest.mark.parametrize('field, value', [
    ('distribution_pricing', True), ('approval_status', 'pending'), ('declined_at', NOW),
])
async def test_direct_link_requires_valid_approval(ledger, field, value):
    db, session, batches = await direct_case(ledger)
    order = db.get(JstOrder, 700)
    order.quote_version_id, order.quote_customer_id = 12, 31
    db.add(AuditLog(business_type='quote', business_id=1, action=VERIFIED, after_data=RECEIPT))
    setattr(db.get(QuoteVersion, 12), field, value)
    db.flush()
    assert not (await list_quote_refs(session, batches, None)).get('700')
    assert not await linked_orders(session, 12, USER)
