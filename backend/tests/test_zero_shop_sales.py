from decimal import Decimal

import pytest

from app.modules.order.jst_order_store import JstOrder
from app.modules.order.zero_shop_sales import verified_zero_shop_dues
from test_shipment_board import board, _seed, NOW, DAY8, ExternalRecord, svc


@pytest.mark.anyio
@pytest.mark.parametrize("problem", ["", "tracking", "online", "line", "refund", "amount",
                                     "currency", "duplicate", "missing", "reversal", "outside"])
async def test_split_sales(board, problem):
    db, session = board
    rows = []
    kind = "普通订单,供销Plus"
    for i in (1, 2):
        issue = problem if i == 2 else ""
        online = str(1 if issue == "online" else i)
        db.add(JstOrder(order_id=i, ordered_at=DAY8, synced_at=NOW, online_order_no=online,
                        payload=dict(status="Sent", shop_id="0", channel="供销分销", is_split=True,
                                     distributor_id=55, amount="30.24", paid_amount="30.24", order_type=kind,
                                     items=[dict(sku="A", quantity=1, amount="30.24")])))
        review = dict(oid=i, outbound=i, ref="group", shipmentDay="2026-12-08", type=kind,
                      source="聚胜算订单利润", reversal=issue == "reversal", shippedQty=1,
                      netSales="30.25" if issue == "amount" else "30.24", refund=int(issue == "refund"),
                      returnedQty=0, adjustment=0, preRefund=0, postRefund=0, freightIncome=0,
                      checks=dict(costDelta=0, grossDelta=0, refundDelta=0, operatingDelta=0))
        if issue != "missing":
            db.add(ExternalRecord(system_type="jushuitan", object_type="shipment_profit_review",
                                  shop_id="0", currency="USD" if issue == "currency" else "CNY",
                                  external_id=str(i), dedupe_key=str(i), payload=review,
                                  first_seen_at=NOW, last_seen_at=NOW, raw_digest="test"))
        rows.append(await _seed(db, session, i, o_id=i, shop_id="0", drp_co_id_from=55,
                                so_id=online, l_id="T1" if issue == "tracking" else f"T{i}",
                                order_type=kind, pay_amount="30.24",
                                items=[dict(ioi_id=i, oi_id=1 if issue == "line" else i,
                                            sku_id="A", qty=1, sale_amount="30.24")]))
    if problem in ("duplicate", "outside"):
        await _seed(db, session, 3, o_id=2 if problem == "duplicate" else 3, l_id="T2",
                    io_date="2026-12-09 11:00:00")
    expected = {} if problem else {1: Decimal("30.24")}
    assert await verified_zero_shop_dues(session, {1}) == expected
    net, _, _ = await svc._board_amounts(session, rows)
    assert [net.get(r.id) for r in rows] == [expected.get(1)] * 2
