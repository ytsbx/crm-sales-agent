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
    for status in ("Confirmed", "Cancelled"):
        row.status = status
        db.flush()
        assert not (await _board_amounts(session, [row, second]))[0]
