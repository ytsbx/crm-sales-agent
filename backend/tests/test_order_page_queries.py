"""订单中心分页：独立 SQLite 下核对查询量、原单范围与档案补全。"""
from datetime import timedelta

import pytest
from sqlalchemy import event, select

from app.modules.customer.model import Customer
from app.modules.order.jst_order_store import JstOrder, grouped_outbound, read_orders
from app.modules.order.router import _page_names
from app.modules.shipment.model import JstBuyerLink, JstDrpLink, JstSalesLink, JstShipment
from app.modules.user.model import User
from test_shipment_board import board, NOW

pytestmark = pytest.mark.anyio


async def test_names_are_batched_without_ambiguous_or_deleted_links(board):
    db, session = board
    db.add_all([User(id=i, username=str(i), password_hash="x", name=f"员工{i}") for i in range(1, 101)])
    db.add_all([Customer(id=i, name=f"客户{i}", deleted_at=NOW if i == 9 else None) for i in range(1, 101)])
    db.add_all([JstBuyerLink(buyer_id="buyer", shop_id="123", customer_id=7),
                JstDrpLink(drp_co_id="456", customer_id=8), JstSalesLink(jst_name="业务", user_id=1)])
    db.commit()
    rows = [dict(order_id=str(i), buyer_id="buyer", sales_staff_name="业务") for i in range(1, 101)]
    rows[0].update(order_type="供销Plus", distributor_id=" 456 ")
    rows[1].update(order_type="供销Plus", distributor_id="404")
    rows[2].update(order_type="普通订单", distributor_id="456")
    assigned = {str(i): {i} for i in range(5, 101)}
    assigned["4"] = {1, 2}
    calls = []
    event.listen(db.get_bind(), "before_cursor_execute", lambda *args: calls.append(args[2]))
    customers, staff = await _page_names(session, rows, assigned, assigned)
    assert len(calls) == 5
    assert customers["1"] == "客户8" and customers["3"] == "客户7"
    assert "2" not in customers and "4" not in customers and "9" not in customers
    assert staff["1"] == "员工1" and "4" not in staff
    assert customers["100"] == "客户100" and staff["100"] == "员工100"


async def test_page_preserves_sibling_batches_and_hides_other_owner_links(board):
    db, session = board
    for oid, owner, quoted, days, parent in (
        (101, 1, False, 3, 100), (102, 2, True, 1, 100), (103, 1, False, 0, 100),
        (201, 1, True, 2, None), (301, 1, False, 4, None),
    ):
        db.add(JstOrder(order_id=oid, ordered_at=NOW, synced_at=NOW, quote_version_id=5 if quoted else None,
                        payload={"channel": "线下批发", "original_order_id": parent}))
        db.add(JstShipment(io_id=oid, o_id=oid, shop_id="1", status="Confirmed", sales_owner_id=owner,
                           io_date=NOW - timedelta(days=days)))
    db.commit()
    calls = []
    event.listen(db.get_bind(), "before_cursor_execute", lambda *args: calls.append(args[2]))

    async def page(n, owners=None):
        return await read_orders(session, None, None, n, None, owner_ids=owners, sort="newest",
                                 page_size=1, shipped_only=True, order_center=True, quote_matched=True)

    first = await page(1)
    assert len(calls) == 2  # 分页与总数一次，订单快照一次。
    assert first["total"] == 2 and first["has_next"] and first["items"][0]["order_id"] == "201"
    assert (await page(2))["items"][0]["order_id"] == "100"
    assert await page(3) == {"total": 2, "has_next": False, "items": []}
    assert (await page(1, [1]))["total"] == 1  # 本人不可见的已关联子单不能让兄弟单进入已匹配页。
    assert (await page(1, [2]))["items"][0]["order_id"] == "100"
    assert (await page(1, []))["total"] == 0
    selected = (await session.execute(grouped_outbound([100, 101], owner_ids=[1]))).all()
    assert [(root, batch.o_id) for root, batch in selected] == [(100, 101), (100, 103)]
    assert not (await session.execute(grouped_outbound([101]))).all()


async def test_page_payment_scope_and_first_batch_keep_other_days_and_owners(board):
    from app.modules.payment.jst_receivables import _visible_roots, page_payment_statuses
    from app.modules.shipment.service import _board_amounts

    db, session = board
    db.add(JstOrder(order_id=100, ordered_at=NOW, synced_at=NOW, payload={"amount": "60", "paid_amount": "60"}))
    batches = {}
    for oid, owner, day, status in ((101, 2, 5, "Cancelled"), (102, 1, 6, "Sent"), (103, 2, 7, "Sent")):
        db.add(JstOrder(order_id=oid, ordered_at=NOW, synced_at=NOW, payload={
            "channel": "线下批发", "original_order_id": 100, "status": status}))
        batches[oid] = JstShipment(io_id=oid, o_id=oid, shop_id="1", status="Confirmed", sales_owner_id=owner,
                                   io_date=NOW, raw={"created": f"2026-12-{day:02d} 08:00:00"})
        db.add(batches[oid])
    db.commit()
    # 只查后批时，仍要找到页外其他人的首批，含已取消的更早子单不计。
    amounts, first, _ = await _board_amounts(session, [batches[103]])
    assert first == {103: batches[102].id} and not amounts
    amounts, _, _ = await _board_amounts(session, list(batches.values()))
    assert amounts == {batches[102].id: 60}
    for owners in (None, [1], [2], [1, 2], []):
        _, roots = _visible_roots(owners, channel="center")
        full = set(await session.scalars(select(roots.c.root)))
        scoped = await page_payment_statuses(session, owners, [100, 102])
        assert set(scoped) == {str(k) for k in full if k in (100, 102)}
        assert bool(scoped) == (owners is None or owners == [1, 2])


async def test_already_joined_physical_order_matches_original_board_filter(board):
    from app.modules.shipment.service import _board_filters

    db, session = board
    for oid, (status, kind) in enumerate((
        (None, None), ("Sent", None), ("Cancelled", None), ("Merged", None),
        (None, "换货订单"), ("Sent", "普通订单, 补发订单"), ("Sent", "普通订单"),
    ), 1):
        db.add(JstOrder(order_id=oid, ordered_at=NOW, synced_at=NOW,
                        payload={"status": status, "order_type": kind}))
    for i in range(1, 10):
        db.add(JstShipment(io_id=i, o_id=i if i != 9 else None, shop_id="1", status="Confirmed",
                           sales_owner_id=1 if i % 2 else 2, io_date=NOW))
    db.commit()
    for owners in (None, [1], [2], []):
        query = select(JstShipment.io_id)
        direct = query.where(*_board_filters(owners))
        joined = query.outerjoin(JstOrder, JstOrder.order_id == JstShipment.o_id).where(
            *_board_filters(owners, joined_order=True))
        expected = set(await session.scalars(direct))
        if owners is None:
            assert expected == {1, 2, 7, 8, 9}
        assert set(await session.scalars(joined)) == expected
