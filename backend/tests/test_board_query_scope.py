"""出库早于原单、跨日拆单和后续撤销都需在下一次查询生效。"""
from types import SimpleNamespace

import pytest
from sqlalchemy import select
from sqlalchemy.dialects import postgresql

from app.modules.integration.model import ExternalRecord
from app.modules.order.jst_order_store import JstOrder
from app.modules.shipment.model import JstShipment
from app.modules.shipment.service import (
    _board_filters, _board_ids, _board_source, _missing_board_dates, daily_fee_ids,
)
from test_shipment_board import NOW, _seed, board


@pytest.mark.anyio
async def test_cross_day_sibling_late_link_cancellation_and_relink(board):
    db, session = board
    fee = await _seed(db, session, 1, o_id=101, items=[dict(
        ioi_id=11, sku_id="KDF", name="【日发快递费】运费", qty=1, sale_price="5", sale_amount="5")])
    await _seed(db, session, 2, o_id=102, created="2026-12-09 00:00:00")
    assert await daily_fee_ids(session, [fee]) == {fee.id}
    orders = [JstOrder(order_id=oid, ordered_at=NOW, synced_at=NOW,
                       payload={"original_order_id": 100, "status": "Sent"}) for oid in (101, 102)]
    db.add_all(orders)
    db.commit()
    assert await daily_fee_ids(session, [fee]) == set()
    for new, excluded in [({"status":"Cancelled", "original_order_id":100}, True),
                          ({"original_order_id":101}, True), ({"original_order_id":100}, False)]:
        orders[1].payload = new
        db.commit()
        assert await daily_fee_ids(session, [fee]) == ({fee.id} if excluded else set())


@pytest.mark.anyio
async def test_joined_board_matches_old_scope_on_late_void_and_transfer(board):
    db, session = board
    a = await _seed(db, session, 1, o_id=101, owner=3)
    b = await _seed(db, session, 2, o_id=102, owner=4)
    c = await _seed(db, session, 3, o_id=None, owner=3)
    for ship in (a, b, c):
        ship.raw = {**ship.raw, "created": ""}
    db.commit()
    async def verify():
        for owners in (None, [], [3], [4], [3, 4]):
            old = set(await session.scalars(select(JstShipment.id).where(*_board_filters(owners))))
            new = list(await session.scalars(select(JstShipment.id).select_from(_board_source()).where(
                *_board_filters(owners, joined_order=True))))
            assert set(new) == old and len(new) == len(old) == await _missing_board_dates(session, owners)
    await verify()
    order = JstOrder(order_id=101, ordered_at=NOW, synced_at=NOW, payload={})
    db.add(order)
    db.commit()
    await verify()
    order.payload = {"status":"Merged"}
    b.sales_owner_id = 3
    db.commit()
    await verify()


@pytest.mark.parametrize("column,cast", [(JstShipment.o_id, "BIGINT[]"), (ExternalRecord.order_key, "VARCHAR")])
def test_report_arrays_preserve_typed_key_and_exclusion(column, cast):
    bind = SimpleNamespace(dialect=postgresql.dialect())
    session = SimpleNamespace(get_bind=lambda: bind)
    values = [column.type.python_type(i) for i in range(1000)]
    sql = (~_board_ids(session, column, values)).compile(dialect=bind.dialect)
    assert "NOT (" in str(sql) and "= ANY (" in str(sql) and cast in str(sql)
    assert list(sql.params.values()) == [values]
