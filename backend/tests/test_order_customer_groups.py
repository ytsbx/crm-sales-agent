import pytest
from app.modules.order.jst_order_store import read_orders
from app.modules.shipment.service import upsert_shipment
from app.modules.customer.model import Customer
from app.modules.shipment.model import JstShipment, JstFreightBill
from test_outbound_margin import outbound
from test_shipment_board import board, NOW


@pytest.mark.anyio
async def test_customer_groups(board):
    db, session = board
    JstFreightBill.__table__.create(db.get_bind(), checkfirst=True)
    db.add(Customer(id=11,name="客户甲"))
    for i, buyer in enumerate(["a","b","c","c","d",None,None,"z"],1):
        await upsert_shipment(session, dict(outbound(i,40),buyer_id=buyer, shop_buyer_id='京喜',
            order_type='供销Plus' if i==8 else '普通订单'), now=NOW)
    db.flush()
    for s in db.query(JstShipment):
        if s.o_id in (1,2):
            s.customer_id=11
    db.commit()

    async def read(view, key=None, term=None, owners=None):
        return await read_orders(session,None,None,1,term,owner_ids=owners,sort='newest',
                                 shipped_only=True,group_view=view,group_key=key)
    data=await read("customers")
    assert data["count"]==2 and data["total"]==1
    assert data["items"][0]["name"]=="客户甲"
    assert (await read("customers","customer:11"))["total"]==2
    pending=await read("pending",term="京喜")
    assert pending["total"]==4 and pending["count"]==5
    assert (await read("pending","buyer:c"))["total"]==2
    assert (await read("customers","buyer:c"))["total"]==0
    assert (await read("pending",owners=[]))["count"]==0
    mixed = await read("all")
    assert (mixed["total"], mixed["count"]) == (5, 7)
    assert {item["name"] for item in mixed["items"]} == {"客户甲", "京喜"}
    assert (await read("all", "buyer:c"))["total"] == 2
    assert (await read("all", "customer:11"))["total"] == 2
