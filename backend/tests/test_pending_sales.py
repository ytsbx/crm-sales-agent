import pytest
from app.modules.order.pending_sales import verified, save
from app.modules.order.jst_paid import exported_supply_totals
from app.modules.shipment.service import _board_amounts
from test_shipment_board import board, _seed


@pytest.mark.anyio
async def test_pending_sales(board):
    db, session = board
    attrs = dict(o_id=55, status="WaitConfirm", order_type="普通订单,供销Plus")
    row = await _seed(db, session, 1, **attrs)
    second = await _seed(db, session, 2, **attrs)
    data = dict(order_id=55, shop_id="1001", status="Delivering", amount="100",
                is_split=False, order_type=attrs["order_type"])
    for changes in [dict(is_split=True), dict(currency="USD"), dict(status="Cancelled"),
                    dict(original_order_id=15), dict(amount=99), dict(shop_id="2")]:
        assert verified(row, {**data, **changes}) is None
    due = verified(row, data)
    assert due == 100
    assert await save(session, row, due, "api") == 1
    assert await save(session, row, due, "api") == 0
    assert (await _board_amounts(session, [row, second]))[0] == {row.id: 100}
    assert not await exported_supply_totals(session, {55})
    row.status = "Confirmed"
    row.pay_amount = None
    db.flush()
    assert (await _board_amounts(session, [row, second]))[0] == {row.id: 100}
    assert not await exported_supply_totals(session, {55})
    row.pay_amount = 99
    db.flush()
    assert not (await _board_amounts(session, [row, second]))[0]
    row.pay_amount = None
    row.shop_id = "other"
    db.flush()
    assert not (await _board_amounts(session, [row, second]))[0]
    row.shop_id = "1001"
    row.status = "Cancelled"
    db.flush()
    assert not (await _board_amounts(session, [row, second]))[0]


@pytest.mark.anyio
async def test_verified_extra_line_only_explains_difference(board, monkeypatch):
    from app.modules.order.pending_sales import save_lines
    from app.modules.shipment import service as svc
    db, session = board
    row = await _seed(db, session, 7, o_id=7196492, status="WaitConfirm", pay_amount="9600",
                      items=[dict(ioi_id=1, sku_id="3153Q", qty=150, sale_price=53, sale_amount=7950)])
    items = (await svc.shipment_items_map(session, [row.id]))[row.id]
    order = dict(order_id="7196492", shop_id="1001", status="Delivering", amount="9600",
                 is_split=False, verification_lines=[
                     dict(sku="3153Q", qty=150, price=53, amount=7950, type="normal"),
                     dict(sku="GSYP", qty=300, price="5.5", amount=1650, type="no_deliver")])
    for change in [dict(is_split=True), dict(currency="USD"), dict(shop_id="other"), dict(amount=7950)]:
        assert not await save_lines(session, row, items, {**order, **change})
    assert await save_lines(session, row, items, order)
    assert not await save_lines(session, row, items, order)
    assert await svc._board_reconciled(session, [row]) == {row.id}
    assert (await _board_amounts(session, [row]))[0] == {row.id: 9600}
    from app.modules.analytics import performance_snapshot as snapshot
    from test_shipment_board import DAY8, DAY9, NOW
    data = await snapshot.build(session, NOW)
    monkeypatch.setattr(snapshot, "current", lambda *args: data)
    result = await svc.daily_board(session, start=DAY8, end=DAY9)
    assert result["items"][0]["counted_review_count"] == 0
    row.pay_amount = 9700
    assert not await svc._board_reconciled(session, [row])


@pytest.mark.anyio
async def test_pending_split_independent_payment(board):
    from app.modules.order.pending_sales import save_split
    from app.modules.order.jst_order_read import split_evidence
    from app.modules.order.jst_order_store import JstOrder
    from test_shipment_board import DAY8, NOW
    db, session = board
    attrs = dict(o_id=55, status="WaitConfirm", order_type="普通订单,供销Plus",
                 l_id="parcel", so_id="online", drp_co_id_from=888, created="2026-12-08 09:00:00",
                 items=[dict(ioi_id=2, oi_id=1234, sku_id='SKU1', qty=1, sale_amount=100)])
    row = await _seed(db, session, 1, **attrs)
    raw = dict(shop_id="1001", o_id=55, status="Delivering", is_split=True, l_id="parcel",
               pay_amount=100, paid_amount=100, items=[dict(amount=100, raw_so_id="group")],
               pays=[dict(pay_id=123, amount=100, status="Confirmed", o_id=55, is_order_pay=True)])
    data = dict(split_evidence(raw), order_id=55, shop_id="1001", distributor_id=888,
                status="Delivering", amount="100", paid_amount="100", online_order_no="online",
                is_split=True, order_type=attrs["order_type"], fulfillment_lines=[
                    dict(oi_id=1233, quantity="0"), dict(oi_id=1234, quantity="1")])
    assert "split_receipt" not in data
    for change in (dict(pays=[]), dict(is_merge=True), dict(currency="USD"), dict(paid_amount=90)):
        assert "pending_receipt" not in split_evidence({**raw, **change})
    for change in (dict(pending_tracking="other"), dict(original_order_id=7), dict(is_merge=True),
                   dict(fulfillment_lines=[]), dict(unsupported_currency=True), dict(paid_amount="90")):
        assert not await save_split(session, row, {**data, **change})
    await _seed(db, session, 2, **dict(attrs, status="Delete", items=[]))
    assert await save_split(session, row, data)
    assert not await save_split(session, row, data)
    async def amounts():
        db.commit()
        return (await _board_amounts(session, [row]))[0]
    assert await amounts() == {row.id: 100}
    assert not await exported_supply_totals(session, {55})
    peer = JstOrder(order_id=56, ordered_at=DAY8, synced_at=NOW, payload={
        "is_split":True, "status":"Sent", "source_group":data["source_group"],
        "split_tracking":"different", "split_receipt":"other"})
    db.add(peer)
    assert await amounts() == {row.id: 100}
    peer.payload = dict(peer.payload, split_receipt=data["pending_receipt"])
    assert not await amounts()
    db.delete(peer)
    db.commit()
    await _seed(db, session, 3, **dict(attrs, so_id="different", o_id=88, items=[]))
    assert not await amounts()
