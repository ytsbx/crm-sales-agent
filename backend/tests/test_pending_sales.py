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
