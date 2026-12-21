from types import SimpleNamespace
from datetime import UTC, timedelta
from decimal import Decimal

import pytest

from app.modules.analytics.customer_margin import margin_report
from app.modules.order.jst_after_sales import import_after_sales
from app.modules.order.jst_order_read import parse_after_sale_page
from app.modules.shipment.model import JstFreightBill
from app.modules.shipment.service import upsert_shipment
from test_shipment_board import board, DAY8, NOW
from test_outbound_margin import outbound


@pytest.mark.anyio
@pytest.mark.parametrize("qty,refund,status,bad,release", [
    (2,100,"SELLER_RECEIVED",0,True), (1,100,"SELLER_RECEIVED",0,False),
    (2,80,"SELLER_RECEIVED",0,False), (2,100,None,0,False),
    (2,100,"SELLER_RECEIVED",1,False)])
async def test_mismatch(board, monkeypatch, qty, refund, status, bad, release):
    from app.core import timebase
    monkeypatch.setattr(timebase, "today_business", lambda: DAY8.date()+timedelta(days=1))
    db, session = board
    JstFreightBill.__table__.create(db.get_bind(), checkfirst=True)
    db.add(JstFreightBill(io_id=1, o_id=1, shop_id="1001", tracking="1", amount=5,
                           checked_at=NOW, shipped_on=DAY8.date()))
    await upsert_shipment(session, outbound(1, 17.3), now=NOW)
    db.commit()
    case = dict(o_id=1, as_id=123, type="普通退货", good_status=status,
                status="Confirmed", refund=refund, items=[dict(sku_id="B", r_qty=qty, defective_qty=bad)])
    for i in range(2):
        rows = parse_after_sale_page(dict(code=0, page_index=1, has_next=False, datas=[case]), 1)
        await import_after_sales(session, rows["items"], captured_at=NOW+timedelta(days=1+i))
        db.commit()
        report = await margin_report(session,date_from=DAY8.date(),date_to=DAY8.date(),
                                     user=SimpleNamespace(data_scope="all",id=1))
        diff, = report["return_differences"]
        assert diff["reference_difference"] is None
        assert report["by_customer"][0]["gross"] is None
        assert report["by_owner"][0]["gross"] == (-5 if release else None)
        assert report["refund_total"] == refund
        if release:
            assert Decimal(diff["reversed_cost"]) == Decimal("34.6")
        else:
            assert diff["reversed_cost"] is None


@pytest.mark.anyio
@pytest.mark.parametrize("mixed", [True, False])
async def test_full_return_with_substitution(board, monkeypatch, mixed):
    from app.core import timebase
    from app.modules.product.model import Sku
    from app.modules.pricing.model import ProductCost
    from app.modules.order.jst_order_store import JstOrder
    monkeypatch.setattr(timebase, "today_business", lambda: DAY8.date()+timedelta(days=1))
    db, session = board
    for model in (Sku, ProductCost, JstFreightBill):
        model.__table__.create(db.get_bind(), checkfirst=True)
    old, new = ("0030406", "0030402") if mixed else ("3343XB-B-12", "3523MSX-B")
    db.add(Sku(id=1, product_id=1, sku_code=new, unit_cost=None))
    db.add(ProductCost(sku_id=1, factory_cost=Decimal("1.2345"), effective_from=DAY8.date(),
                       currency="CNY", cost_complete=True))
    db.add(ProductCost(sku_id=1, factory_cost=99, effective_from=DAY8.date(),
                       stopped_at=NOW))
    value = "62" if mixed else "47.4"
    db.add(JstOrder(order_id=1, ordered_at=NOW, synced_at=NOW, payload=dict(
        status="Sent", amount=value, paid_amount=value, currency="CNY")))
    items = [(old,1,"2.5" if mixed else "34.6")]
    if mixed:
        items += [("1171",10,"0.1"),("0030201",1,"1.3"),("1141",1,"1.5"),("3343XB-B-12",1,"34.6")]
    data = dict(outbound(1, 1), pay_amount=value, items=[
        dict(ioi_id=10+i, sku_id=sku, qty=str(qty), name=sku, cost_price=price)
        for i,(sku,qty,price) in enumerate(items)])
    await upsert_shipment(session, data, now=NOW)
    db.commit()
    case = dict(o_id=1, as_id=123, type="普通退货", good_status="SELLER_RECEIVED",
                status="Confirmed", refund=value, items=[
                    dict(sku_id=new if sku==old else sku, r_qty=qty,
                         combine_sku_id="99117105" if sku=="1171" else None)
                    for sku,qty,_ in items])
    rows = parse_after_sale_page(dict(code=0, page_index=1, has_next=False, datas=[case]), 1)
    await import_after_sales(session, rows["items"], captured_at=NOW)
    db.commit()
    for allowed in (False, True):
        user=SimpleNamespace(data_scope="all", id=1, permissions={"price:manage"} if allowed else set())
        report = await margin_report(session,date_from=DAY8.date(),date_to=DAY8.date(),user=user)
        diff, = report["return_differences"]
        assert diff["sent"] == old+" × 1" and diff["received"] == new+" × 1"
        assert Decimal(diff["reversed_cost"]) == Decimal("40.9" if mixed else "34.6")
        assert diff["reference_difference"] == (("1.2655" if mixed else "33.3655") if allowed else None)
        assert report["by_customer"][0]["cost"] is None
        assert report["by_owner"][0]["product_gross"] == 0
        assert report["by_owner"][0]["cost"] == 0
        assert report["by_owner"][0]["gross"] is None


@pytest.mark.anyio
@pytest.mark.parametrize("problem", ["none", "wrong_link", "missing_receipt", "other_item", "paid_refund"])
async def test_exchange_received_separately(board, monkeypatch, problem):
    from app.core import timebase
    from app.modules.order.jst_order_store import JstOrder
    from app.modules.analytics.customer_margin import shipment_costs

    db, session = board
    JstFreightBill.__table__.create(db.get_bind(), checkfirst=True)
    monkeypatch.setattr(timebase, "today_business", lambda: DAY8.date()+timedelta(days=2))
    for idx in (1, 2):
        data = outbound(idx, 17)
        data["items"][0]["qty"] = 1
        payload = dict(status="Sent", amount="26.5")
        if idx == 2:
            data["order_type"] = "换货订单,供销Plus"
            if problem == "other_item":
                data["items"][0]["sku_id"] = "other"
            payload.update(order_type=data["order_type"], service_parent_id="1",
                           service_case_id="9" if problem == "wrong_link" else "8")
        db.add(JstOrder(order_id=idx, ordered_at=NOW, synced_at=NOW, payload=payload))
        ship, _ = await upsert_shipment(session, data, now=NOW)
        if idx == 1:
            original = ship
        db.add(JstFreightBill(io_id=idx, o_id=idx, shop_id="1001", tracking=str(idx), amount=5,
                               checked_at=NOW, shipped_on=DAY8.date()))
    db.commit()
    await import_after_sales(session, [
        dict(order_id="1", case_id="7", status="Confirmed", type="普通退货",
             goods_status=None if problem == "missing_receipt" else "SELLER_RECEIVED",
             refund_amount="1" if problem == "paid_refund" else "0",
             return_lines=[dict(sku="SKU-1", received="1")]),
        dict(order_id="1", case_id="8", status="Confirmed", type="换货", refund_amount="26.5",
             return_lines=[dict(sku="SKU-1", received="0")]*2),
    ], captured_at=NOW)
    db.commit()
    costs, shipping, _ = await shipment_costs(session, [original])
    assert costs[original.id] == (17 if problem == "none" else None)
    assert shipping[original.id] == 10


def test_deleted_batch_evidence():
    from app.modules.analytics.return_difference import substitution
    row = dict(shop="1", created="2026-12-16 10:19:53", sent={"B":1}, received={"A":1},
               sent_items=[dict(sku_id="B",qty=1,sale_price=47.4)])
    prior = SimpleNamespace(shop_id="1", io_id=5, raw=dict(created="2026-12-16 08:10:38",
                            items=[dict(sku_id="A",qty=1,sale_price="47.4000")]))
    assert substitution(row,[prior]) == "5"
    assert substitution(row,[prior,prior]) is None
    prior.raw["items"][0]["sale_price"] = "46"
    assert substitution(row,[prior]) is None


@pytest.mark.anyio
async def test_no_logistics_awaits_actual_bill(board, monkeypatch):
    from app.core import timebase
    from app.modules.order import jst_freight
    from app.modules.customer.model import Customer
    from app.modules.order.jst_order_store import JstOrder

    db, session = board
    day = DAY8.date()
    monkeypatch.setattr(timebase, "today_business", lambda: day + timedelta(days=1))
    JstFreightBill.__table__.create(db.get_bind(), checkfirst=True)
    db.add(Customer(id=71, name="分销测试"))
    order = JstOrder(order_id=1, ordered_at=NOW, synced_at=NOW, payload=dict(
        channel="供销分销", shop_id="1001", amount="114", paid_amount="114", freight="0",
        currency="CNY", status="Sent", source_group="A", split_tracking="T001", split_receipt="P", is_split=True, merged_split=True))
    db.add(order)
    data = dict(outbound(1,31.2),order_type="普通订单,供销Plus", logistics_company="无需物流",
                pay_amount="114",l_id="T001",freight="0")
    data["items"][0].update(qty=3,sale_amount="114",sale_price="38")
    b, _ = await upsert_shipment(session,data,now=NOW)
    b.customer_id = 71
    db.commit()
    for n, fee in enumerate([None,Decimal("6.12"),None]):
        if n:
            await jst_freight.ingest(session,[(1,1,"T001","1001",day,fee)],
                                     captured_at=NOW.astimezone(UTC)+timedelta(minutes=n),currency="CNY")
            db.commit()
        view=await margin_report(session,date_from=day,date_to=day,customer_id=71,order_view=True,
                                 user=SimpleNamespace(data_scope="all",id=1,has=lambda k:k=="customer:view"))
        result=await jst_freight.summary(session,order,[b],[],has_service=False)
        assert view["no_logistics_pending"] == int(fee is None), (n, result, b.raw.get("logistics_company"))
        assert Decimal(view["product_gross"]) == Decimal("20.4")
        if fee is None:
            assert result["state"] == "待月底对账"
            assert view["gross"] is None
        else:
            assert Decimal(view["gross"]) == Decimal("14.28")
            assert Decimal(result["expense"]) == fee
