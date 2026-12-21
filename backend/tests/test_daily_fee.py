from decimal import Decimal
import pytest
from test_shipment_board import board, _seed, DAY8, DAY9
from app.modules.shipment import service
from app.modules.shipment.outbound_cost import needs_cost, daily_fee_only
from app.modules.order.jst_order_store import read_orders


@pytest.mark.anyio
async def test_fee_from_catalog_and_mixed_sale(board):
    from app.modules.product.model import Sku
    from app.modules.shipment.outbound_cost import fee_codes, retry_missing
    from app.modules.order.sku_margin import has_zero_cost_sale
    from unittest.mock import AsyncMock
    from datetime import datetime, UTC
    db, session = board
    for n, name in enumerate(['【日发快递费】浴桶', '（日发快递费）浴桶', '普通商品', '【日发快递费】旧款'], 1):
        db.add(Sku(id=n, product_id=1, sku_code=f'KDF-{n}', name=name,
                   deleted_at=datetime.now(UTC) if n==4 else None))
    db.flush()
    codes = await fee_codes(session)
    assert codes == {'KDF-1','KDF-2'}
    def line(n):
        return dict(ioi_id=n, name='排水管', sku_id=f'KDF-{n}', qty=1,
                    sale_amount='5', sale_price='5', cost_price=0)
    for n in (1,2,3,4):
        ship = await _seed(db,session,n,o_id=100+n,created='2026-12-08 10:00:00',items=[line(n)])
        assert has_zero_cost_sale(ship,codes) == (n>2)
        assert needs_cost(ship.raw,codes) == (n>2)
    assert needs_cost(dict(items=[line(1),line(3)]), codes)
    assert daily_fee_only(dict(items=[dict(line(1),name='（日发快递费）浴桶')]))
    reader = AsyncMock()
    await retry_missing([dict(io_id=8,status='Confirmed',items=[dict(line(1),cost_price=None)])],
                        reader,set(),codes)
    reader.assert_not_awaited()
    async def count():
        return (await read_orders(session,None,None,1,None,owner_ids=None,sort='newest',
                                  shipped_only=True,daily_fee=True))['total']
    assert await count()==2
    from sqlalchemy import text
    from app.modules.order.distribution_rollup import contains_daily_fees
    db.execute(text("CREATE TABLE drp_fact (root INTEGER, day DATE)"))
    db.execute(text("INSERT INTO drp_fact VALUES (101,'2026-12-08')"))
    assert await contains_daily_fees(session, DAY8.date(), DAY9.date())
    await _seed(db,session,5,o_id=101,created='2026-12-09 10:00:00',items=[dict(line(3),ioi_id=5)])
    assert await count()==1
    assert not await contains_daily_fees(session, DAY8.date(), DAY9.date())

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
