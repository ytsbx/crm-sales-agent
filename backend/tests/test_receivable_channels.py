from types import SimpleNamespace
import pytest
from app.modules.order.jst_order_store import JstOrder
from app.modules.payment.jst_receivables import list_order_receivables
from app.modules.payment.model import PaymentRecord, ReceivablePlan
from app.modules.shipment.model import JstDrpPartner
from app.modules.shipment.service import upsert_shipment
from test_shipment_ledger import ledger, row
from test_jst_receivables import MOMENT


@pytest.mark.anyio
async def test_channel_monthly_review(ledger):
    db, session = ledger
    for model in (JstOrder, PaymentRecord, ReceivablePlan, JstDrpPartner):
        model.__table__.create(session.get_bind(), checkfirst=True)
    db.add(JstDrpPartner(drp_co_id='31', name='测试分销商'))
    for oid in range(1,8):
        db.add(JstOrder(order_id=oid, ordered_at=MOMENT, synced_at=MOMENT,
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
