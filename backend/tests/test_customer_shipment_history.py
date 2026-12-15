"""客户认领聚水潭出库后，历史订单按内部订单号累计。"""

import pytest

from app.modules.customer.model import Customer
from app.modules.customer.stage import historical_order_counts_map
from app.modules.order.jst_order_store import JstOrder
from app.modules.order.model import SalesOrder
from app.modules.shipment.model import JstShipment
from app.modules.shipment.service import claim_shipment, list_shipments, run_sync
from app.modules.user.model import User
from test_shipment_ledger import NOW, ledger, reader_factory, row  # noqa: F401


@pytest.mark.anyio
async def test_claimed_order_history_and_exact_order_lookup(ledger):
    db, session = ledger
    JstOrder.__table__.create(db.get_bind())
    db.add_all([
        User(id=1, username="owner", name="业务员", password_hash="x"),
        Customer(id=10, name="第一家"),
        Customer(id=20, name="第二家"),
        SalesOrder(order_no="CRM-1", customer_id=10, jst_o_id="202"),
        SalesOrder(order_no="CRM-ONLY", customer_id=10),
        SalesOrder(order_no="CRM-2", customer_id=10, status="cancelled"),
        JstOrder(order_id=303, ordered_at=NOW, synced_at=NOW, payload={"status": "Cancelled"}),
    ])

    def shipment(io_id, order_id, customer_id=None, status="Confirmed"):
        return JstShipment(io_id=io_id, o_id=order_id, shop_id="offline", status=status,
                           buyer_id="buyer-A" if order_id == 101 else None, customer_id=customer_id)

    first = shipment(1, 101)
    db.add_all([
        first, shipment(2, 101), shipment(3, 202, 10), shipment(4, 303, 10),
        shipment(5, 404, 10, "Cancelled"), shipment(6, 505, 10, "SentCancelled"),
        shipment(7, None, 10), shipment(8, 808, 20), shipment(9, 101, 20),
    ])
    db.commit()
    assert await historical_order_counts_map(session, [10, 20]) == {10: 1, 20: 2}

    db.add(JstOrder(order_id=202, ordered_at=NOW, synced_at=NOW, payload={}))
    db.commit()
    assert await historical_order_counts_map(session, [10, 20], since=NOW) == {10: 1}
    result = await claim_shipment(session, shipment_id=first.id, customer_id=10,
                                  sales_owner_id=1, operator_id=1, now=NOW)
    assert result["backfilled"] == 1
    assert await historical_order_counts_map(session, [10, 20]) == {10: 2, 20: 2}
    items, total, _ = await list_shipments(session, customer_id=10, jst_o_id=101)
    assert total == 2
    assert {item["io_id"] for item in items} == {1, 2}


@pytest.mark.anyio
async def test_later_sync_adds_another_batch_to_same_customer_order(ledger):
    from datetime import timedelta

    db, session = ledger
    JstOrder.__table__.create(db.get_bind())
    db.add_all([
        User(id=1, username="owner", name="业务员", password_hash="x"),
        Customer(id=10, name="客户"),
    ])
    db.commit()
    first_batch = row(1, o_id=101, io_date="2026-12-08 10:00:00")
    await run_sync(session, reader=reader_factory({2: [first_batch]}), now=NOW, lookback_days=1)
    first = db.query(JstShipment).filter_by(io_id=1).one()
    await claim_shipment(session, shipment_id=first.id, customer_id=10, sales_owner_id=1, operator_id=1, now=NOW)

    later_batch = row(2, o_id=101, io_date="2026-12-09 14:00:00")
    later_run = NOW + timedelta(days=1)
    reader = reader_factory({2: [later_batch], 0: [first_batch]})
    assert (await run_sync(session, reader=reader, now=later_run, lookback_days=1))["inserted"] == 1
    assert (await run_sync(session, reader=reader, now=later_run, lookback_days=1))["inserted"] == 0

    items, total, _ = await list_shipments(session, customer_id=10, jst_o_id=101)
    assert total == 2
    assert [item["io_id"] for item in items] == [2, 1]
    assert await historical_order_counts_map(session, [10]) == {10: 1}
