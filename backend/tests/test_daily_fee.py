from decimal import Decimal
import pytest
from test_shipment_board import board, _seed, DAY8, DAY9
from app.modules.shipment import service
from app.modules.shipment.outbound_cost import needs_cost, daily_fee_only
from app.modules.order.jst_order_store import read_orders

@pytest.mark.anyio
async def test_daily_fee(board):
    db, session = board
    line = dict(ioi_id=11, sku_id='KDF-07', name='【日发快递费】浴桶', qty=1,
                sale_amount='5.01', sale_price='5.01', cost_price=0)
    normal = dict(line, name='浴桶', ioi_id=21)
    assert not needs_cost(dict(items=[line]))
    assert needs_cost(dict(items=[normal]))
    assert not daily_fee_only(dict(items=[line,normal]))
    for i,item in enumerate([line, normal],1):
        await _seed(db,session,i,o_id=100+i,created='2026-12-08 10:00:00',
                    items=[item],pay_amount='47.01',freight='42')
    result = await service.daily_board(session,start=DAY8,end=DAY9)
    assert result['shipment_count']==2
    assert Decimal(result['total_goods_amount'])==Decimal('47.01')
    for fee in (True,False):
        out=await read_orders(session,None,None,1,None,owner_ids=None,sort='newest',
                              shipped_only=True,daily_fee=fee,business_only=not fee)
        assert out['total']==1
    await _seed(db,session,3,o_id=101,created='2026-12-09 10:00:00',
                items=[dict(normal,ioi_id=31)],pay_amount='47.01',freight='42')
    result = await service.daily_board(session,start=DAY8,end=DAY9)
    assert Decimal(result['total_goods_amount'])==Decimal('94.02')
