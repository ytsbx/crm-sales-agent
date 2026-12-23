from datetime import UTC,datetime,timedelta
import pytest
from app.modules.analytics.parcel_profit import groups,balanced,verified_groups,KIND,INDEPENDENT
from app.modules.integration.model import ExternalRecord
from app.modules.order.jst_order_store import JstOrder
from app.modules.shipment.service import upsert_shipment
from test_shipment_board import board,NOW
from test_outbound_margin import outbound


def test_duplicate():
    p=dict(shop_id='a',amount='10',status='Split')
    c=dict(shop_id='a',amount='10',is_split=True)
    assert not balanced(p,[c,c])
    assert balanced(p,[c,dict(c,amount='0')])
    assert not balanced(dict(p,currency='USD'),[c,dict(c,amount='0')])


@pytest.mark.anyio
@pytest.mark.parametrize('split',[True,False])
@pytest.mark.parametrize('independent',[False,True])
async def test_group(board,monkeypatch,split,independent):
    from app.core import timebase
    monkeypatch.setattr(timebase,'today_business',lambda:NOW.date()+timedelta(days=30))
    db,session=board
    stamp=datetime.now(UTC)
    ships=[]
    if split:
        db.add(JstOrder(order_id=3,ordered_at=NOW,synced_at=stamp,payload=dict(
            status='Split',shop_id='1001',amount='200')))
    for i in (1,2):
        data=outbound(i,30)
        data.update(l_id='YT'+str(i if split else 1),so_id='X'+str(i))
        ship,_=await upsert_shipment(session,data,now=NOW)
        ships.append(ship)
        ship.updated_at=stamp
        order=dict(shop_id='1001',amount='100',status='Sent',channel='线下批发')
        if split:
            order.update(is_split=True,original_order_id=3)
        db.add(JstOrder(order_id=i,ordered_at=NOW,synced_at=stamp,payload=order))
    db.flush()
    assert len([g async for g in groups(session,[1])])==1
    for i in (1,2):
        assert not await verified_groups(session,ships)
        payload=dict(byInternalId=True,ref='X'+str(i),oid=str(i),outbound=str(i),source='聚胜算订单利润',
            type='普通订单',shipmentDay=str(timebase.to_business(ships[i-1].io_date).date()),reversal=False,shippedQty='2',
            refund='0',preRefund='0',postRefund='0',classifiedCost='0',adjustment='0',netSales='100',
            salesCost='60',gross='40',shippedCost='60',returnedQty='0',returnedCost='0',expenses=str(i),
            operatingProfit=str(40-i))
        if independent:
            payload.update(sourceOnly=True,proofKind='关联出库',channel='线下',peerOrders=['1','2'],
                           jstDue='100',manualCost='0',otherCost='0',refundCost='0')
        e=ExternalRecord(system_type='jushuitan',object_type=INDEPENDENT if independent else KIND,shop_id='1001',dedupe_key=str(i),
            external_id=str(i),currency='CNY',raw_digest='test',payload=payload,first_seen_at=stamp,last_seen_at=stamp)
        db.add(e)
        db.flush()
    assert len(await verified_groups(session,ships))==2
    if independent:
        from app.modules.analytics.profit_source import verified
        assert sum(r['product_gross'] for r in (await verified(session,ships)).values()) == 80
        for override in [dict(peerOrders=['1']),dict(sourceOnly=False),dict(proofKind='业务月结'),
                         dict(jstDue='20'),dict(otherCost='1'),dict(channel='供销'),dict(refundCost='1')]:
            e.payload=dict(payload,**override)
            db.flush()
            assert not await verified(session,ships)
        e.payload=payload
        e.last_seen_at=stamp-timedelta(days=8)
        db.flush()
        assert not await verified(session,ships)
        e.last_seen_at=stamp
    e.payload=dict(payload,ref='wrong')
    db.flush()
    assert not await verified_groups(session,ships)
