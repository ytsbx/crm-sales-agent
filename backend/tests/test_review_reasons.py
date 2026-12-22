from types import SimpleNamespace as Row

import pytest

from app.modules.order.review_reasons import describe, review_reasons
from app.modules.shipment.model import JstFreightBill
from test_shipment_board import board, _seed


def batch(day, track, status='Confirmed'):
    return Row(io_date=day, raw=dict(l_id=track,logistics_company='顺丰'), status=status,
               o_id=71,shop_id='a',labels='寄样,撤销发货,预发货')


def test_changed_tracking_requires_cancelled_predecessor_and_unmatched_bill():
    s = batch(2,'SF4575')
    old = batch(1,'ST2246','Cancelled')
    bill = Row(o_id=71,shop_id='a',tracking='ST2246')
    text = describe(s,[],[old],bill)[0]['detail']
    assert '4575' in text and '2246' in text and '尚未匹配' in text
    bill.tracking='SF4575'
    assert not describe(s,[],[old],bill)
    for other in [batch(1,'ST2246'),batch(3,'ST2246','Cancelled'),batch(1,'SF4575','Cancelled')]:
        assert not describe(s,[],[other],None)
    assert not describe(s,[],[old,old],None)


def test_pending_is_not_refunded():
    case=dict(status='WaitConfirm',goods_status='SELLER_RECEIVED',refund_amount='36.5',case_id='12')
    s=batch(2,'A')
    r=describe(s,[case],[],None)[0]
    assert r['case_id']=='12' and '申请退款 ¥36.50' in r['detail'] and '尚未确认退款' in r['detail']
    assert '¥' not in describe(s,[dict(case,unsupported_currency=True)],[],None)[0]['detail']
    assert not describe(s,[dict(case,status='Confirmed')],[],None)


@pytest.mark.anyio
async def test_visible_changes_only(board):
    db,session=board
    JstFreightBill.__table__.create(db.get_bind(),checkfirst=True)
    await _seed(db,session,1,o_id=71,owner=2,l_id='ST2246',status='Cancelled')
    await _seed(db,session,2,o_id=71,owner=3,l_id='SF4575',labels='撤销发货',
                order_type='普通订单,供销Plus',io_date='2026-12-08 11:00:00')
    from app.modules.shipment.model import JstShipment
    s=db.query(JstShipment).filter_by(io_id=2).one()
    assert not await review_reasons(session,[s],[3])
    assert (await review_reasons(session,[s],None))[0]['title']=='运单已更换'
