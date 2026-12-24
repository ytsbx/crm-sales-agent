from decimal import Decimal

import pytest
from sqlalchemy import select
from app.modules.integration.model import ExternalRecord
from app.modules.order.split_web_payment import evidence, save_verified
from app.modules.order.jst_paid import exported_supply_totals
from app.modules.shipment.service import _board_amounts
from test_shipment_board import board, _seed


def sample(oid=88):
    item = dict(内部订单号=oid, 店铺编号=1001, 线上订单号="s8", 订单类型="普通订单,供销+",
                下单时间="2026-10-01 09:00:00", 商品编码="sku", 数量=1,
                应付金额="100", 已付金额=100, 运费="2", 商品金额="49")
    log = dict(oid=str(oid), receipt="f"*32, owners=[str(oid)], amount="100", time="2026-10-01 09:10:00")
    return {oid: [item, dict(item)]}, {oid: "platform"}, [log]


@pytest.mark.parametrize("change", [dict(币种="USD"),dict(已付金额=90),dict(运费=0),
    dict(商品金额=48),dict(店铺编号=0),dict(订单类型="补发"),dict(商品编码=""),dict(数量=-1)])
def test_block_inconsistent_line(change):
    rows, hints, logs = sample()
    rows[88][-1].update(change)
    assert not evidence(rows, hints, logs)


def test_require_independent_log():
    rows, hints, logs = sample()
    assert evidence(rows, hints, logs)[88]["due"] == Decimal("100")
    for change in [dict(owners=[]),dict(owners=["88","89"]),dict(amount=101),
                   dict(time="2026-09-01 00:00:00"),dict(receipt="")]:
        assert not evidence(rows, hints, [{**logs[0],**change}])
    assert not evidence(rows,hints,logs*2)
    other, refs, more = sample(89)
    assert not evidence(rows|other,hints|refs,logs+more)


@pytest.mark.anyio
async def test_sales_only_and_recheck_collisions(board):
    db, session = board
    row = await _seed(db,session,1,o_id=88,so_id="s8",l_id="track",order_type="普通订单,供销Plus")
    value = evidence(*sample())[88]
    assert not await save_verified(session,row,{**value,"shop":"2"})
    assert await save_verified(session,row,value)
    assert not await save_verified(session,row,value)
    assert "f"*32 not in str(db.scalar(select(ExternalRecord)).payload)
    assert not await exported_supply_totals(session,{88})
    assert (await _board_amounts(session,[row]))[0] == {row.id:100}
    other = await _seed(db,session,2,o_id=89,so_id="s9",l_id="track2",order_type="普通订单,供销Plus")
    assert not await save_verified(session,other,{**value,"online":"s9"})
    await _seed(db,session,3,o_id=90,so_id="s10",l_id="track",order_type="普通订单,供销Plus")
    assert not (await _board_amounts(session,[row]))[0]


@pytest.mark.anyio
async def test_no_online_ref_requires_stable_shipment_and_confirmed_case(board):
    from app.modules.order.jst_after_sales import import_after_sales
    from test_shipment_board import NOW

    db, session = board
    row = await _seed(db, session, 1, o_id=88, so_id=None, l_id="track", order_type="普通订单,供销Plus")
    value = evidence(*sample())[88]
    anchor = row.io_id, row.raw_digest
    assert not await save_verified(session, row, value, anchor=anchor)
    await import_after_sales(session, [dict(order_id="88", case_id="17", status="Confirmed",
        refund_amount="100", type="退货退款", modified_at="2026-10-03 08:00:00")],
        captured_at=NOW, export_fallback=True)
    assert not await save_verified(session, row, value, anchor=(2, row.raw_digest))
    assert await save_verified(session, row, value, anchor=anchor)
    row.raw_digest = "changed"
    db.flush()
    assert not (await _board_amounts(session, [row]))[0]


@pytest.mark.anyio
async def test_company_uses_adjusted_profit_and_keeps_sales_separate(board):
    from app.modules.order.jst_after_sales import import_after_sales
    from app.modules.analytics.split_company import verified_reports
    from app.modules.erp.collection import record_digest
    from test_shipment_board import NOW

    db, session = board
    ship = await _seed(db, session, 1, o_id=88, so_id="s8", l_id="track",
                       order_type="普通订单,供销Plus")
    assert await save_verified(session, ship, evidence(*sample())[88])
    await import_after_sales(session, [dict(order_id="88", case_id="17", status="Confirmed",
        refund_amount="100", type="退货退款", modified_at="2026-10-03 08:00:00")],
        captured_at=NOW, export_fallback=True)
    data = dict(oid="88", ref="platform", type=ship.order_type, shipmentDay="2026-12-08",
                source="聚胜算订单利润", sourceOnly=True, channel="供销", reversal=False,
                outbound="1", jstPaid="100", jstDue="100", netSales="6", adjustment="6",
                refund="100", salesCost="0", gross="6", shippedCost="61.45", returnedCost="61.45",
                shippedQty="2", operatingProfit="-2.89", expenses="8.89",
                checks=dict(grossDelta="0", refundDelta="0", costDelta="0", operatingDelta="0"))
    values = dict(system_type="jushuitan", shop_id=ship.shop_id, external_id="88", dedupe_key="88",
                  object_type="source_only_profit_review", currency="CNY", payload=data)
    fact = ExternalRecord(**values, raw_digest=record_digest(values), first_seen_at=NOW,last_seen_at=NOW)
    db.add(fact)
    db.flush()
    report = (await verified_reports(session, [ship]))[ship.id]
    assert report["product_gross"] == report["net"] == 6
    assert report["operatingProfit"] == Decimal("-2.89")
    assert (await _board_amounts(session, [ship]))[0] == {ship.id: 0}
    for change in [dict(ref="other"),dict(outbound="2"),dict(adjustment="0"),
                   dict(refund="99"),dict(shippedQty="1"),dict(gross="100"),dict(checks={})]:
        fact.payload = {**data, **change}
        db.flush()
        assert not await verified_reports(session, [ship])


@pytest.mark.anyio
async def test_missing_staff_then_unique_account_on_new_orders(board):
    from app.modules.shipment.service import upsert_shipment
    from app.modules.user.model import User
    from test_shipment_board import NOW, row

    db, session = board
    name = "测试员工（供销）"
    before, _ = await upsert_shipment(session, row(1, order_staff_name=name), now=NOW)
    assert before.sales_owner_id is None
    db.add(User(id=7, username="later", name="测试员工", password_hash="x"))
    db.flush()
    after, _ = await upsert_shipment(session, row(2, order_staff_name=name), now=NOW)
    assert after.sales_owner_id == 7 and before.sales_owner_id is None
