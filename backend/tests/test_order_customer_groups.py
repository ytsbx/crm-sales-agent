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
            s.shop_name=f"门店{s.o_id}"
            s.sales_staff_name=f"业务员{s.o_id}"
    db.commit()

    async def read(view, key=None, term=None, owners=None):
        return await read_orders(session,None,None,1,term,owner_ids=owners,sort='newest',
                                 shipped_only=True,group_view=view,group_key=key)
    data=await read("customers")
    assert data["count"]==2 and data["total"]==1
    summary = data["items"][0]
    assert summary["batch_count"] == 2 and summary["refund_count"] == 0
    assert summary["latest_order"] == "2"
    assert (summary["shop"], summary["staff"]) == ("门店2", "业务员2")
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


@pytest.mark.anyio
async def test_customer_margin_separates_goods_and_freight(board, monkeypatch):
    from decimal import Decimal
    from app.modules.order import distribution

    db, session = board
    for i in (1, 2):
        await upsert_shipment(session, dict(outbound(i, 40), buyer_id="same",
                              shop_buyer_id="买家甲", order_type="普通订单"), now=NOW)
    db.commit()
    costs = {1: Decimal("40"), 2: Decimal("0")}
    fees = {1: None, 2: Decimal("0")}
    sales = {1: Decimal("80"), 2: Decimal("20")}

    async def amounts(session, batches):
        ships = [ship for batch in batches for ship in batch]
        return ({s.id: sales[s.o_id] for s in ships}, {},
                {s.id: Decimal("20") for s in ships if s.o_id == 1})

    async def expenses(session, ships):
        return ({s.id: costs[s.o_id] for s in ships}, {s.id: fees[s.o_id] for s in ships}, {})

    monkeypatch.setattr(distribution, "grouped_amounts", amounts)
    monkeypatch.setattr(distribution, "shipment_costs", expenses)

    async def summary():
        result = await read_orders(session, None, None, 1, None, owner_ids=None, sort="newest",
                                   shipped_only=True, group_view="all")
        item, = result["items"]
        return item

    async def overview(key=None, owners=None):
        return await read_orders(session, None, None, 1, None, owner_ids=owners, sort="newest",
                                 shipped_only=True, group_view="all", group_key=key,
                                 summary_only=True, page_size=1)

    totals = await overview()
    assert totals["refund"] == "20" and totals["net"] == "100" and totals["product_gross"] == "60"
    assert (await overview(owners=[]))["net"] == "0"
    assert (await overview("buyer:other"))["items"] == []
    item = await summary()
    assert item["refund"] == "20" and item["product_gross"] == "60"
    assert item["gross"] is None and item["missing_freight"] == 1
    fees[1] = Decimal("7.50")
    item = await summary()
    assert (await overview("buyer:same"))["items"][0]["freight"] == "7.50"
    assert item["gross"] == "52.50" and item["product_gross"] == "60"
    costs[1] = None
    item = await summary()
    assert item["missing_cost"] == 1 and item["product_gross"] is item["gross"] is None
    costs[1] = Decimal("40")
    sales[2] = None
    item = await summary()
    partial = await overview()
    assert partial["net"] == "80" and partial["net_missing"] == partial["product_gross_missing"] == 1
    assert item["net"] is item["product_gross"] is item["gross"] is None
