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
            s.shop_id=str(s.o_id)
            s.shop_name=f"门店{s.o_id}"
            s.sales_staff_name=f"业务员{s.o_id}"
    db.commit()

    async def read(view, key=None, term=None, owners=None):
        return await read_orders(session,None,None,1,term,owner_ids=owners,sort='newest',
                                 shipped_only=True,group_view=view,group_key=key)
    for page, owners in [(1, None), (99, None), (1, [])]:
        async def listing(**kw):
            return await read_orders(session, None, None, page, None, owner_ids=owners, sort="newest",
                                     shipped_only=True, group_view="all", page_size=1, **kw)
        combined = await listing(include_overview=True)
        assert combined.pop("overview") == await listing(summary_only=True)
        assert combined == await listing()
    data=await read("customers")
    assert data["count"]==2 and data["total"]==1
    summary = data["items"][0]
    assert summary["batch_count"] == 2 and summary["refund_count"] == 0
    assert summary["shops"] == ["门店2", "门店1"]
    assert summary["latest_order"] == "2"
    assert summary["latest_buyer"] == "京喜"
    assert (summary["shop"], summary["staff"]) == ("门店2", "业务员2")
    assert data["items"][0]["name"]=="客户甲"
    assert (await read("customers","customer:11"))["total"]==2
    pending=await read("pending",term="京喜")
    assert pending["total"]==4 and pending["count"]==5
    assert (await read("pending","buyer:c"))["total"]==2
    async def targeted(oid, owners=None):
        return await read_orders(session,None,None,1,None,owner_ids=owners,sort='newest',
            shipped_only=True,group_view='pending',group_key='buyer:c',refresh_roots=[oid])
    assert [str(o["order_id"]) for o in (await targeted(3))["items"]] == ["3"]
    assert (await targeted(5))["total"] == 0
    assert (await targeted(3, []))["total"] == 0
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

    async def expenses(session, ships, *, differences=None):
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
    assert len(item["shops"]) == 1
    assert (await overview("buyer:same"))["items"][0]["shops"] == item["shops"]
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


def test_sku_margin_by_outbound_line():
    from decimal import Decimal
    from types import SimpleNamespace
    from app.modules.order.sku_margin import line_index, sku_margin

    def margin(cost, currency="CNY", duplicate=False, amount="100", verified=None, bundle=None):
        line = dict(ioi_id=12, sku_id="A", qty=2, sale_amount=amount, cost_price=cost, combine_sku_id=bundle)
        batch = SimpleNamespace(status="Confirmed", raw=dict(currency=currency, items=[line] * (2 if duplicate else 1)))
        item = SimpleNamespace(ioi_id=12, sku_id="A", qty=Decimal(2), sale_amount=Decimal(amount), line_ok=True)
        return sku_margin(item, line_index(batch), verified)

    assert margin(0, verified="60") == "40.0%"
    assert margin(0, verified="60", bundle="KIT") == "成本待核实"
    assert margin(30, verified="83") == "40.0%"
    assert margin(30) == "40.0%"
    assert margin(55) == "-10.0%"
    assert margin(50) == "0.0%"
    assert margin(0) == margin(None) == "成本待核实"
    assert margin(20, duplicate=True) is None
    assert margin(10, amount="0") is None
    assert margin(20, currency="USD") is None


@pytest.mark.anyio
async def test_zero_outbound_cost_not_full_customer_profit(board, monkeypatch):
    from decimal import Decimal
    from app.modules.order import distribution
    db, session = board
    JstFreightBill.__table__.create(db.get_bind(), checkfirst=True)
    await upsert_shipment(session, outbound(1, 0), now=NOW)
    db.commit()

    async def amounts(session, batches):
        return {s.id: Decimal("100") for batch in batches for s in batch}, {}, {}

    monkeypatch.setattr(distribution, "grouped_amounts", amounts)
    async def read(overview):
        return await read_orders(session, None, None, 1, None, owner_ids=None, sort="newest",
                                 shipped_only=True, group_view="all", summary_only=overview)
    item, = (await read(False))["items"]
    assert item["zero_cost"] and item["product_gross"] is None and item["net"] == "100"
    summary = await read(True)
    assert summary["product_gross_missing"] == 1 and summary["product_gross"] is None


def test_known_subtotals_do_not_replace_incomplete_totals():
    from app.modules.order.distribution import summarize
    orders = [dict(net='817', gross=None, product_gross='0', refund='0', date='2026-12-17'),
              dict(net=None, gross=None, product_gross=None, refund='0', date='2026-12-17')]
    item = summarize({'a': dict(orders=orders)}, 1, 10, True, 2)['items'][0]
    assert item['net'] is None and item['net_known'] == '817' and item['net_missing'] == 1
    assert item['product_gross_known'] == '0'
    assert item['gross_known'] is None and item['gross_missing'] == 2


@pytest.mark.parametrize("unpriced", [False, True])
def test_service_orders_do_not_hide_sales(unpriced):
    from app.modules.order.distribution import summarize
    sale = dict(net="81.90", refund="0", product_gross="15", gross=None, date="2026-12-18")
    service = dict(sale, service_only=True, net=None, product_gross=None, refund="3")
    orders = [sale, service, service]
    if unpriced:
        orders.append(dict(sale, net=None, product_gross=None))
    result = summarize({"d": dict(orders=orders)}, 1, 20, True, len(orders))["items"][0]
    assert result["count"] == len(orders) and result["service_count"] == 2
    assert result["refund"] == "6" and result["gross_missing"] == 1 + int(unpriced)
    if unpriced:
        assert result["net"] is None and result["net_known"] == "81.90" and result["net_missing"] == 1
    else:
        assert result["net"] == "81.90" and result["product_gross"] == "15"
    only = summarize({"d": dict(orders=[service])}, 1, 20, True, 1)["items"][0]
    assert only["net"] is None and only.get("net_missing", 0) == 0 and only["service_count"] == 1


@pytest.mark.anyio
async def test_order_center_sales_and_product_gross(board):
    from decimal import Decimal
    from types import SimpleNamespace
    from app.modules.order.router import list_jst_orders
    from app.modules.order.jst_order_store import JstOrder

    db, session = board
    JstFreightBill.__table__.create(db.get_bind(), checkfirst=True)
    for oid, cost in [(1, 40), (2, 0)]:
        db.add(JstOrder(order_id=oid, ordered_at=NOW, synced_at=NOW, payload={"amount": "100"}))
        await upsert_shipment(session, outbound(oid, cost), now=NOW)
    db.commit()
    response = await list_jst_orders(page=1, page_size=20, online_no=None, quote_matched=False,
        user=SimpleNamespace(id=1, data_scope="all"), session=session)
    orders = {row["order_id"]: row for row in response["data"]["items"]}
    assert orders["1"]["confirmed_goods"] == [{"sku": "SKU-1", "name": "桶", "quantity": "2"}]
    assert orders["1"]["amount"] == "100"
    assert Decimal(orders["1"]["product_gross"]) == 20
    assert orders["2"]["product_gross"] is None
