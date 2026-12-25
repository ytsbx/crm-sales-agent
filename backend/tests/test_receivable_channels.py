from datetime import UTC, datetime
from types import SimpleNamespace
import pytest
from app.modules.order.jst_order_store import JstOrder
from app.modules.payment.jst_receivables import list_order_receivables
from app.modules.payment.model import PaymentRecord, ReceivablePlan
from app.modules.shipment.model import JstDrpPartner
from app.modules.shipment.service import upsert_shipment
from test_shipment_ledger import ledger, row
from test_jst_receivables import MOMENT

MONTHLY_ACTIVE = datetime(2026, 12, 20, 4, tzinfo=UTC)


@pytest.mark.anyio
async def test_channel_monthly_review(ledger):
    db, session = ledger
    for model in (JstOrder, PaymentRecord, ReceivablePlan, JstDrpPartner):
        model.__table__.create(session.get_bind(), checkfirst=True)
    db.add(JstDrpPartner(drp_co_id='31', name='测试分销商'))
    for oid in range(1,8):
        db.add(JstOrder(order_id=oid, ordered_at=MONTHLY_ACTIVE, synced_at=MOMENT,
                        payload=dict(amount=None if oid == 4 else '100', paid_amount='0',
                                     monthly_billing=oid != 6, finance_settled=oid==7)))
        await upsert_shipment(session,row(oid,o_id=oid,drp_co_id_from='31',
            order_type='普通订单' if oid==1 else '普通订单,供销Plus'),now=MOMENT)
    db.commit()
    async def load(channel='distribution',**kwargs):
        return await list_order_receivables(session,SimpleNamespace(id=99,data_scope='all'),
            order_no=None,page=1,page_size=10,channel=channel,**kwargs)
    assert (await load('business'))['total']==1
    assert (await load())['total']==6
    assert (await load(outstanding_only=True))['total']==1
    assert [r['jst_order_id'] for r in (await load(ledger_tab='review'))['items']]==['4']
    result=await load(ledger_tab='monthly')
    assert result['groups']==[dict(key='drp:31',name='测试分销商',count=3,amount='300.00')]
    assert (await load(ledger_tab='monthly',group_key='drp:31'))['total']==3
    assert (await load('business',ledger_tab='monthly',group_key='drp:31'))['total']==0


@pytest.mark.anyio
async def test_monthly_web_due_only(ledger):
    from decimal import Decimal
    from app.modules.order.jst_paid import ExternalRecord, SYSTEM, MONTHLY_WEB_KIND, record_digest, monthly_web_dues
    db, session = ledger
    for model in (ExternalRecord, JstOrder, PaymentRecord, ReceivablePlan, JstDrpPartner):
        model.__table__.create(session.get_bind(), checkfirst=True)
    for oid in (1, 2, 3, 4):
        await upsert_shipment(session, row(oid, o_id=oid, shop_name="【拼多多】测试", pay_amount=None,
            labels="月结（业务用）" + (",已退款" if oid == 2 else "")), now=MOMENT)
        fact = dict(system_type=SYSTEM, shop_id="1001", object_type=MONTHLY_WEB_KIND,
                    external_id=str(oid), dedupe_key=str(oid), currency="CNY", amount=Decimal("28.90"),
                    payload=dict(io_id=oid, status="已发货", split=oid == 3, merged=oid == 4, refund_mark=False),
                    first_seen_at=MOMENT, last_seen_at=MOMENT)
        db.add(ExternalRecord(**fact, raw_digest=record_digest(fact)))
    db.commit()
    assert await monthly_web_dues(session, [1,2,3,4]) == {1: Decimal("28.90")}
    result = await list_order_receivables(session, SimpleNamespace(id=99, data_scope='all'),
        order_no=None, page=1, page_size=10, channel='business', ledger_tab='monthly')
    assert result['total'] == 1
    assert result['groups'][0]['amount'] == '28.90'


@pytest.mark.anyio
async def test_quote_centers_require_verified_receipt(ledger):
    from app.core.audit import AuditLog
    from app.modules.order.jst_order_store import read_orders
    db, session = ledger
    for model in (JstOrder, PaymentRecord, ReceivablePlan, AuditLog):
        model.__table__.create(session.get_bind(), checkfirst=True)
    for oid in (1, 2, 3):
        db.add(JstOrder(order_id=oid, ordered_at=MOMENT, synced_at=MOMENT,
                        payload=dict(amount="100", paid_amount="0")))
        await upsert_shipment(session, row(oid, o_id=oid), now=MOMENT)
    for oid, action in [(1, "verified"), (1, "verified"), (2, "reserved")]:
        db.add(AuditLog(business_type="quote", business_id=5,
                        action="jst_order_submission_" + action, after_data={"order_id": str(oid)}))
    db.commit()

    async def orders(only, owners=None):
        return await read_orders(session, None, None, 1, None, owner_ids=owners,
                                 sort="newest", shipped_only=True, quote_only=only)

    async def bills(no=None, **kwargs):
        return await list_order_receivables(session, SimpleNamespace(id=99, data_scope="all"),
            order_no=no, page=1, page_size=10, channel="quote", **kwargs)

    assert (await orders(False))["total"] == 3
    assert [x["order_id"] for x in (await orders(True))["items"]] == ["1"]
    assert (await orders(True, []))["total"] == 0
    assert [x["jst_order_id"] for x in (await bills())["items"]] == ["1"]
    assert (await bills("2"))["total"] == 0
    assert (await bills("3"))["total"] == 0
    assert (await bills(outstanding_only=True))["total"] == 1


@pytest.mark.anyio
async def test_order_center_includes_offline_without_expanding_receivables(ledger):
    from app.core.audit import AuditLog
    from app.modules.order.jst_order_store import read_orders
    db, session = ledger
    for model in (JstOrder, AuditLog):
        model.__table__.create(session.get_bind(), checkfirst=True)
    for oid, fields in enumerate([
        {}, dict(shop_name="{线下}定制"), dict(shop_name="平台", labels="月结（业务用）"),
        dict(order_type="供销Plus"), dict(shop_name="平台"), dict(status="WaitConfirm"),
        dict(shop_name="平台"), dict(shop_name="平台"),
    ], 1):
        await upsert_shipment(session, row(oid, o_id=oid, **fields), now=MOMENT)
    db.add(JstOrder(order_id=8, ordered_at=MOMENT, synced_at=MOMENT, payload={"channel": "业务月结"}))
    for oid in (1, 7):
        db.add(AuditLog(business_type="quote", business_id=5,
                        action="jst_order_submission_verified", after_data={"order_id": str(oid)}))
    db.commit()

    async def load(owners=None, matched=None):
        return await read_orders(session, None, None, 1, None, owner_ids=owners, sort="newest",
                                 shipped_only=True, order_center=True, quote_matched=matched)

    result = await load()
    assert {r["order_id"]: r["from_quote"] for r in result["items"]} == {
        "1": True, "2": False, "3": False, "7": True, "8": False,
    }
    assert result["total"] == 5
    assert (await load([]))["total"] == 0
    db.add(JstOrder(order_id=2, ordered_at=MOMENT, synced_at=MOMENT, payload={}, quote_version_id=21))
    db.add(AuditLog(business_type="quote", business_id=5, action="jst_order_submission_verified", after_data={}))
    db.commit()
    assert {r["order_id"] for r in (await load(matched=True))["items"]} == {"1", "2", "7"}
    assert {r["order_id"] for r in (await load(matched=False))["items"]} == {"3", "8"}


@pytest.mark.anyio
async def test_center_payment_statuses_and_scope(ledger):
    from app.core.audit import AuditLog
    from app.modules.payment.jst_receivables import page_payment_statuses
    db, session = ledger
    for model in (JstOrder, PaymentRecord, ReceivablePlan, AuditLog):
        model.__table__.create(session.get_bind(), checkfirst=True)
    for oid in range(1, 10):
        db.add(JstOrder(order_id=oid, ordered_at=MONTHLY_ACTIVE, synced_at=MOMENT,
                        payload=dict(amount="100", paid_amount={2:"20", 3:"0"}.get(oid,"100"),
                                     monthly_billing=oid in (4,5), finance_settled=oid == 5)))
        await upsert_shipment(session, row(oid, o_id=oid, shop_name="平台" if oid in (8,9) else "线下批发",
            order_type="供销Plus" if oid == 6 else "普通订单",
            status="WaitConfirm" if oid == 7 else "Confirmed"), now=MOMENT)
    db.add(AuditLog(business_type="quote", business_id=5, action="jst_order_submission_verified",
                    after_data={"order_id":"9"}))
    db.commit()
    async def load(**kwargs):
        return await list_order_receivables(session, SimpleNamespace(id=99,data_scope="all"),
            order_no=None, page=1, page_size=20, channel="center", **kwargs)
    expected = {"1":"已付清", "2":"部分付款", "3":"未付款", "4":"未结清", "5":"已结清", "9":"已付清"}
    assert await page_payment_statuses(session, None, list(range(1,10))) == expected
    assert await page_payment_statuses(session, [], [1]) == {}
    assert {r["jst_order_id"]:r["payment_status"] for r in (await load())["items"]} == expected
    assert (await load(outstanding_only=True))["total"] == 2
    assert (await load(ledger_tab="monthly"))["total"] == 1
