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
    old,_=await upsert_shipment(session,dict(outbound(5,10),o_id=4,l_id='old'),now=NOW)
    old.status='Cancelled'
    db.commit()
    window=(date(2026,11,1),date(2026,12,22))
    fees=await daily_fees(session,*window)
    assert [r['oid'] for r in fees['rows']]==['1']
    result=await exceptions(session,*window)
    assert {r['oid']:r['category'] for r in result}=={'2':'其他待核实','4':'运单已更换'}


def test_replacement_needs_case_for_confirmation():
    from app.modules.analytics.order_reviews import replacement_progress
    attrs=dict(shop_id='1',so_id='X',io_date=NOW,raw={'items':[{'sku_id':'a','qty':2}]})
    s=NS(o_id=1,**attrs)
    other=NS(o_id=3,pay_amount=0,**attrs)
    cases=[('1',{'case_id':'abc','status':'Confirmed'})]
    payload={'service_parent_id':'1','service_case_id':'abc'}
    assert replacement_progress(s,[(other,{})],cases)==(other,False)
    assert replacement_progress(s,[(other,payload)],cases)==(other,True)
    assert not replacement_progress(s,[(other,payload)],[])
    assert not replacement_progress(s,[(other,payload)]*2,cases)
    assert not replacement_progress(s,[(other,dict(payload,service_parent_id='2'))],cases)
    other.raw={'items':[{'sku_id':'a','qty':1}]}
    assert not replacement_progress(s,[(other,payload)],cases)


@pytest.mark.anyio
async def test_replaced_tracking_only_accepts_current_bill(board):
    from app.modules.analytics.order_reviews import DONE, FOLLOW
    db,session=board
    JstFreightBill.__table__.create(db.get_bind(),checkfirst=True)
    current,_=await upsert_shipment(session,dict(outbound(8,10),l_id='current'),now=NOW)
    old,_=await upsert_shipment(session,dict(outbound(9,10),o_id=8,l_id='old'),now=NOW)
    old.status='Cancelled'
    bill=JstFreightBill(io_id=current.io_id,o_id=8,shop_id=current.shop_id,tracking='old',
        shipped_on=current.io_date.date(),amount=Decimal('3.4567'),checked_at=NOW)
    db.add(bill)
    db.commit()
    window=(date(2026,11,1),date(2026,12,22))
    assert (await exceptions(session,*window))[0]['status']==FOLLOW
    bill.tracking='current'
    db.commit()
    assert (await exceptions(session,*window))[0]['status']==DONE
