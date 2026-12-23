from datetime import date
from decimal import Decimal
from types import SimpleNamespace as NS

import pytest
from app.modules.analytics.order_reviews import daily_fees, exceptions, fee_amount, return_detail
from app.modules.shipment.service import upsert_shipment
from app.modules.shipment.model import JstFreightBill
from test_shipment_board import board, NOW
from test_outbound_margin import outbound


def test_fee_evidence():
    s = NS(raw={},pay_amount=None,order_type='普通订单,供销Plus')
    assert fee_amount(s,{},(Decimal('6'),Decimal('5.0101')))[0]==Decimal('5.0101')
    assert fee_amount(s,{},(Decimal('6'),None))[0] is None
    s.pay_amount=Decimal('5.01')
    assert fee_amount(s,{'is_split':True},None)[0] is None
    assert fee_amount(s,{'is_split':True},None,s.pay_amount)[0]==s.pay_amount
    assert fee_amount(s,{'amount':'7'},None)[0] is None
    assert fee_amount(s,{'amount':'5.01','currency':'USD'},None)[0] is None


def test_shared_track_no_guessing():
    s = NS(o_id=123,raw={'items':[{'sku_id':'red','qty':1}]})
    cases = [(124,dict(status='WaitConfirm',return_lines=[dict(sku='red',received=1)]))]
    assert '尚未确认' in return_detail([s],cases)
    assert '与 123' in return_detail([s],cases)
    assert '无法唯一' in return_detail([s,s],cases)
    cases[0][1]['status']='Confirmed'
    assert '已确认' in return_detail([s],cases)


@pytest.mark.anyio
async def test_scope_and_groups(board):
    db,session=board
    JstFreightBill.__table__.create(db.get_bind(),checkfirst=True)
    for i in (1,2,3,4):
        data=outbound(i,10)
        if i in (1,2):
            data['items'][0]['name']='【日发快递费】测试'
        if i==2:
            data['items'].append(dict(data['items'][0],ioi_id=880,name='普通商品',sku_id='other'))
        ship,_=await upsert_shipment(session,data,now=NOW)
        if i==3:
            ship.labels='特殊单'
        if i==4:
            ship.labels='寄样,撤销发货'
    db.commit()
    window=(date(2026,11,1),date(2026,12,22))
    fees=await daily_fees(session,*window)
    assert [r['oid'] for r in fees['rows']]==['1']
    result=await exceptions(session,*window)
    assert {r['oid']:r['category'] for r in result}=={'2':'其他待核实','4':'寄样运费'}
